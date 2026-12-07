import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// Vite runs this file in Node; the project carries no Node typings for one variable.
declare const process: { env: Record<string, string | undefined> }

// The backend's port: TRANSCODER_PORT, as `make dev` passes it, or 8020.
const backend = `127.0.0.1:${process.env.TRANSCODER_PORT || 8020}`

// The path the app is served under, e.g. https://tvplus-self-serve-dev.samsungcloud.tv/transcoder/.
// The page and the API (`/transcoder/api`) both live below it, so the Transcoder shares a host
// with other services without claiming `/`. VITE_BASE_PATH=/ serves it at the root.
const trimmed = (process.env.VITE_BASE_PATH || '/transcoder/').replace(/^\/+|\/+$/g, '')
const prefix = trimmed ? `/${trimmed}` : ''
const base = `${prefix}/`

// The backend serves /api with no prefix; nginx strips it in production and this proxy strips
// it in development, so the app uses the same paths in both.
const proxy = {
  [`${prefix}/api`]: {
    target: `http://${backend}`,
    changeOrigin: true,
    rewrite: (path: string) => path.slice(prefix.length),
  },
}

export default defineConfig({
  base,
  plugins: [react()],
  server: { port: 5173, host: true, proxy },
  // `vite preview` serves the production bundle the way nginx does, for a local check.
  preview: { port: 8090, host: true, proxy },
  build: {
    outDir: 'dist',
    sourcemap: false,
    chunkSizeWarningLimit: 1200,
    rollupOptions: {
      output: { manualChunks: { react: ['react', 'react-dom', 'react-router-dom'] } },
    },
  },
})
