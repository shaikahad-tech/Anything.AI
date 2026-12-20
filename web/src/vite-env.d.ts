/// <reference types="vite/client" />

/**
 * The only environment variables this app reads. Declaring them here means a
 * typo in `import.meta.env.VITE_API_URL` is a type error rather than an
 * undefined at runtime.
 */
interface ImportMetaEnv {
  readonly VITE_API_BASE?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
