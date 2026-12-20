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
        // React is shared by both routes, so it is grouped once. `@xyflow/react`
        // is deliberately *not* named here: as a manual chunk it landed in the
        // entry's preload list, so `index.html` shipped a
        // `<link rel="modulepreload" href="flow-*.js">` and the home route
        // downloaded 187 kB of graph engine it never renders. Left to Rollup, it
        // stays inside the lazy `workspace-page` chunk.
        manualChunks: {
          react: ['react', 'react-dom', 'react-router-dom'],
        },
      },
    },
  },
});
