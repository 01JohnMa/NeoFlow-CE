import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import path from 'path'

export default defineConfig({
  plugins: [react()],
  build: {
    rollupOptions: {
      output: {
        // 依赖单独成包：应用代码发版时浏览器缓存的依赖不用重下。
        manualChunks: {
          react: ['react', 'react-dom', 'react-router-dom'],
          supabase: ['@supabase/supabase-js'],
          data: ['@tanstack/react-query', 'axios', 'zustand'],
          ui: ['@base-ui/react/dialog', '@base-ui/react/menu', '@base-ui/react/select', '@base-ui/react/tooltip'],
        },
      },
    },
  },
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
    },
  },
  server: {
    port: 3000,
    host: '0.0.0.0',
    allowedHosts: true,
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8080',  // 使用 IPv4 地址，避免 IPv6 解析问题
        changeOrigin: true,
      },
      '/supabase/auth/v1': {
        target: 'http://127.0.0.1:9999',
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/supabase\/auth\/v1/, ''),
      },
      '/supabase/rest/v1': {
        target: 'http://127.0.0.1:3002',
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/supabase\/rest\/v1/, ''),
      },
    },
  },
})
