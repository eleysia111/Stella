/// <reference types="vite/client" />

/**
 * 由 vite.config.ts 的 define 在构建期替换为布尔字面量：
 * dev server 下为 true，生产构建为 false。
 * 契约测试在 CommonJS/vm 环境加载源码时该标识符不存在，
 * 使用处一律先用 typeof 守卫。
 */
declare const __STELLA_DEV__: boolean

/** 由 vite.config.ts 的 define 替换：dev server 且指向 fixture 时为 true，使用处同样先 typeof 守卫。 */
declare const __STELLA_FIXTURE__: boolean
