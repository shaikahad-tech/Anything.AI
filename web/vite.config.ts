import { fileURLToPath, URL } from 'node:url';
import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

/**
 * Vite configuration.
 *
 * Two things matter here beyond the React plugin:
 *
 * 1. `@/*` is resolved here *and* in tsconfig.app.json — the alias is the only
 *    import style the source uses, so a mismatch is a build failure, not a
 *    runtime surprise.
 * 2. The dev server proxies `/api` and `/ws` to the FastAPI backend so the SPA
 *    can be developed against `VITE_API_BASE` unset (same-origin) when someone
 *    prefers that to a CORS-enabled localhost:8000.
 */
export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
    },
  },
  server: {
    port: 5173,
    strictPort: false,
    proxy: {
      '/api': {
        target: 'http://localhost:8000',
        changeOrigin: true,
      },
      '/ws': {
        target: 'ws://localhost:8000',
        ws: true,
      },
    },
  },
  build: {
    target: 'es2020',
    sourcemap: false,
    chunkSizeWarningLimit: 900,
    rollupOptions: {
      output: {
        // React Flow is the heaviest dependency and only the workspace route
        // needs it; keeping it in its own chunk means the home route never
        // downloads the graph engine.
        manualChunks: {
          react: ['react', 'react-dom', 'react-router-dom'],
          flow: ['@xyflow/react'],
        },
      },
    },
  },
});
