import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// Development only: the app calls same-origin "/api" (see src/api.ts) and the dev server forwards it to the
// backend, so no CORS setup is needed. Override the target with VERISHIFT_API_PROXY (e.g. http://127.0.0.1:8001).
const apiTarget = process.env.VERISHIFT_API_PROXY || 'http://127.0.0.1:8000'

export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      '/api': { target: apiTarget, changeOrigin: true },
    },
  },
})
