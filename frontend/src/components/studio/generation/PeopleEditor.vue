<template>
  <div class="people-editor">
    <StellaAlert type="info" title="身边的人只能由你来写" description="这里关系到真实的你和你的朋友，模型不会编造。写好后可以让 AI 润色措辞，它不会加人，也不会加关系或特点。可以留空，以后再补。" />

    <ul v-if="people.length" class="people-editor__list">
      <li v-for="(person, index) in people" :key="index" class="people-editor__item">
        <StellaAvatar :name="person.name" :size="32" />
        <div class="people-editor__body">
          <span class="people-editor__name">{{ person.name }}</span>
          <span class="people-editor__meta">{{ person.relation }}{{ person.encounterable ? ' · 能遇到' : ' · 不会出现在日程里' }}</span>
          <span v-if="person.traits?.length" class="people-editor__meta">{{ person.traits.join('、') }}</span>
        </div>
        <StellaButton variant="text" size="sm" :disabled="disabled" @click="edit(index)">编辑</StellaButton>
        <StellaButton variant="text" size="sm" :disabled="disabled" @click="remove(index)">移除</StellaButton>
      </li>
    </ul>
    <StellaEmpty v-else size="sm" title="还没有写任何人" description="没有身边的人也可以完成，她的世界里只是不会出现其他人物。" />

    <div class="people-editor__form">
      <div class="people-editor__row">
        <label class="people-editor__field">
          <span>名字</span>
          <StellaInput v-model="form.name" :maxlength="30" :disabled="disabled" :error="formError.name ?? false" aria-label="名字" />
        </label>
        <label class="people-editor__field">
          <span>和她是什么关系</span>
          <StellaInput v-model="form.relation" :maxlength="50" :disabled="disabled" :error="formError.relation ?? false" aria-label="关系" />
        </label>
      </div>
      <label class="people-editor__field">
        <span>特点（一行一条，可空）</span>
        <StellaTextarea v-model="form.traits" :autosize="{ minRows: 2, maxRows: 6 }" :disabled="disabled" aria-label="特点" />
      </label>
      <label class="people-editor__field">
        <span>她不要提的事（一行一条，可空）</span>
        <StellaTextarea v-model="form.doNotSay" :autosize="{ minRows: 2, maxRows: 6 }" :disabled="disabled" aria-label="不要提的事" />
      </label>
      <StellaSwitch v-model="form.encounterable" label="她平时能遇到这个人" :disabled="disabled" />
      <div class="people-editor__actions">
        <StellaButton v-if="editing !== null" variant="ghost" size="sm" :disabled="disabled" @click="resetForm">取消</StellaButton>
        <StellaButton size="sm" :disabled="disabled" @click="commit">{{ editing === null ? '添加这个人' : '保存修改' }}</StellaButton>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { reactive, ref, watch } from 'vue'
import { StellaAlert, StellaAvatar, StellaButton, StellaEmpty, StellaInput, StellaSwitch, StellaTextarea } from '@/components/ui'
import type { GenerationPerson } from '@/api/roleGeneration'

/**
 * 第 9 步「身边的人」：只收用户写的人物（B5 §5.4）。D14 起可以让 AI 润色措辞，结果由父组件经 replace() 换入。
 * 字段只给用户能提供的（名字、关系、能否遇到、特点、不要提的事）；对白、年龄、生日这类不收。
 * 采纳时由父组件把 people 交给 accept（origin:"user"）。
 */
const props = withDefaults(defineProps<{ initial: GenerationPerson[]; disabled?: boolean }>(), { disabled: false })
const emit = defineEmits<{ change: [people: GenerationPerson[]] }>()

const people = ref<GenerationPerson[]>(props.initial.map(person => ({ ...person })))
const editing = ref<number | null>(null)
const form = reactive({ name: '', relation: '', traits: '', doNotSay: '', encounterable: true })
const formError = reactive<{ name?: string; relation?: string }>({})

const lines = (text: string) => text.split('\n').map(line => line.trim()).filter(Boolean)

function resetForm() {
  Object.assign(form, { name: '', relation: '', traits: '', doNotSay: '', encounterable: true })
  editing.value = null
  formError.name = undefined
  formError.relation = undefined
}

function edit(index: number) {
  const person = people.value[index]
  Object.assign(form, {
    name: person.name, relation: person.relation, encounterable: person.encounterable,
    traits: (person.traits ?? []).join('\n'), doNotSay: (person.do_not_say ?? []).join('\n')
  })
  editing.value = index
}

function remove(index: number) {
  people.value.splice(index, 1)
  if (editing.value === index) resetForm()
}

function commit() {
  const name = form.name.trim()
  const relation = form.relation.trim()
  formError.name = name ? undefined : '写个名字或称呼'
  formError.relation = relation ? undefined : '写一下关系'
  if (!name || !relation) return
  const duplicate = people.value.some((person, index) => person.name === name && index !== editing.value)
  if (duplicate) {
    formError.name = '已经有同名的人了'
    return
  }
  const person: GenerationPerson = { name, relation, encounterable: form.encounterable, traits: lines(form.traits), do_not_say: lines(form.doNotSay) }
  if (editing.value === null) people.value.push(person)
  else people.value.splice(editing.value, 1, person)
  resetForm()
}

/** 采纳时交出的内容（契约 §5.4 的 people 结构） */
function read() {
  return { people: people.value.map(person => ({ ...person })) }
}

/** G16：「用这个」把润色结果整份换进来；表单里没添加的人一并清掉 */
function replace(rows: GenerationPerson[]) {
  people.value = rows.map(person => ({ ...person }))
  resetForm()
}

// 父组件据此判断「AI 润色」能不能点、编辑区和候选是否一致
watch(people, value => emit('change', value.map(person => ({ ...person }))), { deep: true, immediate: true })

defineExpose({ read, replace, hasUnsaved: () => Boolean(form.name.trim() || form.relation.trim()) })
</script>

<style scoped>
.people-editor {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.people-editor__list {
  display: flex;
  flex-direction: column;
  margin: 0;
  padding: 0;
  list-style: none;
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-md);
}

.people-editor__item {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  padding: var(--spacing-sm) var(--spacing-md);
}

.people-editor__item + .people-editor__item {
  border-top: 1px solid var(--color-border-light);
}

.people-editor__body {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-width: 0;
}

.people-editor__name {
  color: var(--color-text-primary);
  font-weight: var(--font-weight-medium);
}

.people-editor__meta {
  font-size: var(--font-size-small);
  color: var(--color-text-tertiary);
}

.people-editor__form {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
  padding: var(--spacing-md);
  border: 1px dashed var(--color-border);
  border-radius: var(--radius-md);
}

.people-editor__row {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: var(--spacing-md);
}

.people-editor__field {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  font-size: var(--font-size-small);
  color: var(--color-text-secondary);
}

.people-editor__actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--spacing-sm);
}
</style>
