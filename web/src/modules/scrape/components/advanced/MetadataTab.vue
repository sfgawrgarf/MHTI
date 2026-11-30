<script setup lang="ts">
/**
 * 高级设置 - 元数据标签页
 *
 * 状态在父组件：formData 与开关均经 props 传入。
 */
import { reactive } from 'vue'
import { NForm, NFormItem, NSwitch } from 'naive-ui'
import type { AdvancedSettingsForm } from '@/modules/scrape/types'
import GlobalSwitchRow from '@/modules/scrape/components/advanced/GlobalSwitchRow.vue'

const props = defineProps<{
  formData: AdvancedSettingsForm
  useGlobal: boolean
}>()

const formData = reactive(props.formData)

const emit = defineEmits<{
  'update:useGlobal': [value: boolean]
}>()
</script>

<template>
  <GlobalSwitchRow
    :model-value="useGlobal"
    @update:model-value="emit('update:useGlobal', $event)"
  />
  <template v-if="!useGlobal">
    <NForm :model="formData" label-placement="left" label-width="auto" class="settings-form">
      <NFormItem label="刮削标题">
        <div class="switch-with-hint">
          <NSwitch :value="true" disabled />
          <span class="field-hint">当前版本始终启用，暂不支持关闭</span>
        </div>
      </NFormItem>
      <NFormItem label="刮削简介">
        <div class="switch-with-hint">
          <NSwitch :value="true" disabled />
          <span class="field-hint">当前版本始终启用，暂不支持关闭</span>
        </div>
      </NFormItem>
      <NFormItem label="生成NFO文件">
        <NSwitch v-model:value="formData.nfo_enabled" />
      </NFormItem>
    </NForm>
  </template>
</template>

<style scoped>
/* 表单样式 */
.settings-form {
  padding: 8px 0;
}

.settings-form :deep(.n-form-item) {
  margin-bottom: 16px;
}

.switch-with-hint {
  display: flex;
  align-items: center;
  gap: 8px;
}

.field-hint {
  font-size: 12px;
  color: var(--text-3);
}
</style>
