from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    # App
    ENVIRONMENT: Literal["development", "test", "production"] = "development"
    DEBUG: bool = False
    SECRET_KEY: str = "dev-secret-key-change-in-production-min32"
    CORS_ORIGINS: list[str] = ["http://localhost:3000"]

    # PostgreSQL
    DATABASE_URL: str = "postgresql+asyncpg://rhm:rhm@localhost:5432/rabbithole"
    SYNC_DATABASE_URL: str = "postgresql://rhm:rhm@localhost:5432/rabbithole"

    # Neo4j
    NEO4J_URI: str = "bolt://localhost:7687"
    NEO4J_USER: str = "neo4j"
    NEO4J_PASSWORD: str = "rabbitholepass"

    # Redis
    REDIS_URL: str = "redis://localhost:6379/0"

    # Qdrant
    QDRANT_URL: str = "http://localhost:6333"
    QDRANT_API_KEY: str = ""
    QDRANT_COLLECTION: str = "claims"

    # S3 / MinIO
    S3_ENDPOINT: str = "http://localhost:9000"
    S3_ACCESS_KEY: str = "minioadmin"
    S3_SECRET_KEY: str = "minioadmin"
    S3_BUCKET: str = "rabbithole-blobs"
    S3_REGION: str = "us-east-1"

    # Celery
    CELERY_BROKER_URL: str = "redis://localhost:6379/1"
    CELERY_RESULT_BACKEND: str = "redis://localhost:6379/2"

    # Auth (Clerk). Issuer and audience are verified; JWKS is fetched from the
    # issuer's well-known endpoint unless CLERK_JWKS_URL overrides it.
    CLERK_SECRET_KEY: str = ""
    CLERK_PUBLISHABLE_KEY: str = ""
    CLERK_ISSUER: str = ""
    CLERK_AUDIENCE: str = ""
    CLERK_JWKS_URL: str = ""
    JWKS_CACHE_TTL_SECONDS: int = 3600
    # Minimum spacing between JWKS refreshes. An unknown ``kid`` may force one
    # refresh; this bound is what stops unauthenticated traffic turning that into
    # a fetch amplifier (audit S3).
    JWKS_MIN_REFRESH_SECONDS: int = Field(default=30, ge=1)
    # Negative cache for kids the provider does not serve: at most one refresh
    # per kid per TTL window, and never more than JWKS_REJECTED_KID_MAX entries.
    JWKS_REJECTED_KID_TTL_SECONDS: int = Field(default=300, ge=1)
    JWKS_REJECTED_KID_MAX: int = Field(default=256, ge=1)
    # Reject tokens that carry no ``azp`` (Clerk's authorized-party binding).
    # Audit S1: this used to be a silent accept. Set False only for a deployment
    # whose tokens legitimately have no azp; the production guard below refuses
    # to start with it off.
    REQUIRE_TOKEN_AZP: bool = True

    # Observability
    LANGFUSE_SECRET_KEY: str = ""
    LANGFUSE_PUBLIC_KEY: str = ""
    LANGFUSE_HOST: str = "https://cloud.langfuse.com"
    SENTRY_DSN: str = ""
    OTEL_EXPORTER_OTLP_ENDPOINT: str = ""

    # RAG tuning
    RAG_TOP_K: int = 12
    RAG_CONTEXT_BUDGET_TOKENS: int = 6000
    RAG_DENSE_SCORE_FLOOR: float = 0.25

    # Rate limiting
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_CREATE_PER_HOUR: int = 10
    RATE_LIMIT_LLM_PER_HOUR: int = 50

    # Token budget per rabbit hole, in USD
    MAX_COST_PER_RABBIT_HOLE: float = Field(default=2.0, gt=0)

    @model_validator(mode="after")
    def _production_guards(self) -> Settings:
        """
        Refuse to start in production with development defaults.

        The original dev auth bypass was gated on DEBUG alone, so a production
        deployment with DEBUG=true and no Clerk key would have accepted every
        request as the same synthetic user.
        """
        if self.ENVIRONMENT != "production":
            return self

        problems: list[str] = []
        if self.DEBUG:
            problems.append("DEBUG must be False in production")
        if self.SECRET_KEY.startswith("dev-secret-key"):
            problems.append("SECRET_KEY is still the development default")
        if not self.CLERK_SECRET_KEY:
            problems.append("CLERK_SECRET_KEY is required in production")
        if not self.CLERK_ISSUER:
            problems.append("CLERK_ISSUER is required in production (JWT issuer check)")
        if "*" in self.CORS_ORIGINS:
            problems.append("CORS_ORIGINS must not be a wildcard in production")
        if not [o for o in self.CORS_ORIGINS if o and o.strip()]:
            # An empty allowlist cannot bind a token to an authorized party, and
            # ``_verify_authorized_party`` fails closed on it (audit S1).
            problems.append("CORS_ORIGINS must list at least one origin in production")
        if not self.REQUIRE_TOKEN_AZP:
            # Turning the azp requirement off leaves issuer verification as the
            # only party binding; that is not acceptable for production (S1).
            problems.append("REQUIRE_TOKEN_AZP must be True in production")
        if self.NEO4J_PASSWORD == "rabbitholepass":
            problems.append("NEO4J_PASSWORD is still the development default")
        if self.S3_SECRET_KEY == "minioadmin":
            problems.append("S3_SECRET_KEY is still the development default")

        if problems:
            raise ValueError("unsafe production configuration: " + "; ".join(problems))
        return self

    @property
    def auth_configured(self) -> bool:
        return bool(self.CLERK_SECRET_KEY and self.CLERK_ISSUER)

    @property
    def dev_auth_bypass(self) -> bool:
        """True only for an explicitly local, non-production run with no Clerk."""
        return self.ENVIRONMENT == "development" and self.DEBUG and not self.CLERK_SECRET_KEY


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]


settings = get_settings()
