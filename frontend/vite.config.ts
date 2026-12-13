import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { fileURLToPath } from 'node:url'

// https://vitejs.dev/config/
export default defineConfig(({ command }) => ({
  plugins: [vue()],
  // 开发期标志，供 src/api/client.ts 决定是否注入本地验收用的默认 API Key。
  // 用 define 而不是 import.meta.env：契约测试把那些文件转成 CommonJS 在 vm 里跑，
  // import.meta 在那里是解析期错误。
  define: {
    __STELLA_DEV__: JSON.stringify(command === 'serve'),
    // fixture 模式只在 dev server 下、且显式指向 fixture 时开启；生产构建恒为 false
    __STELLA_FIXTURE__: JSON.stringify(
      command === 'serve' && (process.env.STELLA_FIXTURE === '1' || Boolean(process.env.VITE_PROXY_TARGET))
    )
  },
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url))
    }
  },
  server: {
    port: 5173,
    host: true,
    proxy: {
      '/api': {
        // 用 127.0.0.1 而不是 localhost：uvicorn 只监听 IPv4，
        // 而 Node 17+ 可能把 localhost 解析成 ::1，导致代理 ECONNREFUSED → 浏览器看到 500。
        //
        // 默认仍指向生产 API 的 8765，不改变既有用法。需要对着合成 fixture 做
        // 错误注入验收时，用 VITE_PROXY_TARGET 指到 fixture 端口，避免占用 8765：
        //   FIXTURE_PORT=8766 node tests/fixtures/memory-2.0-fixture-server.mjs
        //   VITE_PROXY_TARGET=http://127.0.0.1:8766 npm run dev
        target: process.env.VITE_PROXY_TARGET || 'http://127.0.0.1:8765',
        changeOrigin: true,
        rewrite: (path) => path,
        configure: (proxy) => {
          proxy.on('error', (err, _req, res) => {
            console.error('[vite proxy] /api -> 127.0.0.1:8765 失败:', err.message)
            if (res && 'writeHead' in res && !res.headersSent) {
              res.writeHead(502, { 'Content-Type': 'application/json' })
            }
            if (res && 'end' in res) {
              res.end(
                JSON.stringify({
                  success: false,
                  error: {
                    code: 'PROXY_UNAVAILABLE',
                    message: '无法连接到后端 127.0.0.1:8765，请确认 python -m app 正在运行'
                  }
                })
              )
            }
          })
          // Node 收到上游响应头后要等第一块正文才真正发给浏览器。SSE 带游标连接时后端没有新事件，
          // 第一块是 15 秒后的心跳，诊断页会一直显示「正在连接」。这里在代理写完响应头后立即发出。
          proxy.on('proxyRes', (proxyRes, _req, res) => {
            if (!String(proxyRes.headers['content-type'] ?? '').startsWith('text/event-stream')) return
            process.nextTick(() => {
              if (!res.headersSent) res.flushHeaders()
            })
          })
        }
      }
    }
  },
  build: {
    outDir: 'dist',
    sourcemap: false,
    rollupOptions: {
      output: {
        // three.js 单独分包，避免与业务代码合并成超大 chunk
        manualChunks: {
          three: ['three']
        }
      }
    }
  }
}))
