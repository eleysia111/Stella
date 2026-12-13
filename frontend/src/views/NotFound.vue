<template>
  <div class="not-found">
    <!-- 放在玻璃卡片上：页面背景是星空图，亮区上的文字达不到 4.5:1 对比度 -->
    <StellaGlassCard padding="lg" class="not-found-content">
      <p class="error-code">404</p>
      <h2>页面未找到</h2>
      <p class="hint">抱歉，您访问的页面不存在</p>
      <RouterLink to="/" class="back-link">
        <StellaButton variant="primary">返回首页</StellaButton>
      </RouterLink>
    </StellaGlassCard>
  </div>
</template>

<script setup lang="ts">
import { RouterLink } from 'vue-router'
import { StellaButton, StellaGlassCard } from '@/components/ui'
</script>

<style scoped>
.not-found {
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 100%;
}

.not-found-content {
  text-align: center;
  min-width: 360px;
}

/* 业务视图字号只取 5 级（积木规范 §3.2），404 用最大一级 + 等宽字体区分，不再放 120px 大字 */
.error-code {
  font-family: var(--font-family-mono);
  font-size: var(--font-size-h3);
  font-weight: var(--font-weight-bold);
  color: var(--color-primary-cyan);
  margin: 0;
  line-height: 1.5;
}

h2 {
  font-size: var(--font-size-title);
  color: var(--color-text-primary);
  margin: var(--spacing-sm) 0 var(--spacing-md);
}

.hint {
  color: var(--color-text-secondary);
  margin: 0 0 var(--spacing-xl);
}

.back-link {
  text-decoration: none;
}
</style>
