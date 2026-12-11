import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwind from '@tailwindcss/vite'

export default defineConfig({
  plugins: [react(), tailwind()],
  server: {
    proxy: {
      '/api': { target: 'http://127.0.0.1:8000', ws: true },
      '/health': 'http://127.0.0.1:8000',
      '/ready': 'http://127.0.0.1:8000',
    },
  },
  build: {
    rolldownOptions: { output: { manualChunks(id) {
      if (id.includes('/node_modules/livekit-client/')) return 'media'
      if (id.includes('/node_modules/recharts/')) return 'charts'
    } } },
  },
})
