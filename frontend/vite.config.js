import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// base: './' — 설치 경로가 어디든 상대 경로로 동작해야 한다 (PyInstaller 번들 포함)
// proxy  — 개발 중에만 쓴다. 배포본은 백엔드가 dist/ 를 직접 서빙한다
export default defineConfig({
  plugins: [react()],
  base: './',
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    // 외부 CDN을 쓰지 않는다. 모든 자산을 번들에 넣는다 (오프라인 구동)
    assetsInlineLimit: 8192,
  },
  server: {
    port: 5173,
    proxy: {
      '/api': 'http://127.0.0.1:8777',
    },
  },
})
