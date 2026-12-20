<script setup lang="ts">
import { useRouter } from 'vue-router'
import { useAuthStore } from '../stores/auth'

const router = useRouter()
const auth = useAuthStore()

function goHome() {
  router.push(auth.token ? auth.homePath : '/login')
}
</script>

<template>
  <div class="not-found-page">
    <el-result
      icon="warning"
      title="404"
      sub-title="页面不存在或访问路径已失效"
    >
      <template #extra>
        <el-button type="primary" @click="goHome">返回首页</el-button>
      </template>
    </el-result>
  </div>
</template>

<style scoped>
.not-found-page {
  min-height: 70vh;
  display: flex;
  align-items: center;
  justify-content: center;
}
</style>
