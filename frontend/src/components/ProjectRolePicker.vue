<script setup>
defineProps({
  label: { type: String, required: true },
  roles: { type: Array, required: true },
  required: Boolean
})
const selected = defineModel({ type: Array, required: true })
</script>

<template>
  <fieldset class="role-picker">
    <legend>{{ label }} <small v-if="required">（至少选一项）</small></legend>
    <div v-if="roles.length" class="role-options">
      <label v-for="role in roles" :key="role.id">
        <input v-model="selected" type="checkbox" :value="role.id" />
        <span>{{ role.name }}</span>
      </label>
    </div>
    <p v-else class="muted">暂无可选角色</p>
    <small class="muted">已选 {{ selected.length }} 个角色</small>
  </fieldset>
</template>

<style scoped>
.role-picker { min-width: 0; margin: 0; padding: 0; border: 0; }
legend { margin-bottom: 6px; padding: 0; color: #465f68; font-weight: 600; font-size: 13px; }
legend small { display: inline; }
.role-options {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 175px), 1fr));
  gap: 2px 12px;
  max-height: 148px;
  overflow: auto;
  background: #fff;
  border: 1px solid #cfdee4;
  border-radius: 6px;
  padding: 6px 10px;
}
label { display: flex; flex-direction: row; align-items: center; min-width: 0; gap: 8px; padding: 5px 0; cursor: pointer; }
label span { overflow-wrap: anywhere; }
.role-picker > small { display: block; margin-top: 5px; }
.role-options input { width: auto; margin: 0; flex: none; accent-color: #176776; }
</style>
