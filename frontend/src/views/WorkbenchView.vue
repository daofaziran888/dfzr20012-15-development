<template>
  <section class="page" :data-module="meta.key">
    <header class="page-head">
      <div>
        <h2>{{ meta.name }}</h2>
        <p class="page-desc">{{ meta.desc }}</p>
      </div>
      <div class="page-actions">
        <button class="btn primary" data-testid="open-create" type="button" @click="openCreate">
          登记{{ meta.entity }}
        </button>
        <button class="btn" data-testid="export" type="button" @click="exportRows">
          导出{{ meta.name }}清单
        </button>
      </div>
    </header>

    <form
      v-if="isScanner"
      class="scan-form"
      data-testid="scan-form"
      @submit.prevent="submitScan"
    >
      <h3>提交条款判断请求</h3>
      <div class="scan-grid">
        <label class="create-field">
          <span>被扫合同</span>
          <input v-model="scanForm.contract" data-testid="scan-contract" placeholder="合同名称" required />
        </label>
        <label class="create-field">
          <span>补充协议编号（逗号分隔，留空取该合同全部协议）</span>
          <input v-model="scanForm.amendments" data-testid="scan-amendments" placeholder="AMEN-0002,AMEN-0003" />
        </label>
        <label class="create-field">
          <span>实际交付日期（已核实）</span>
          <input v-model="scanForm.actualDate" data-testid="scan-actual-date" placeholder="2026-12-30" />
        </label>
        <label class="create-field">
          <span>预测交付日期（仅计划，不作判定依据）</span>
          <input v-model="scanForm.forecastDate" data-testid="scan-forecast-date" placeholder="2026-12-29" />
        </label>
      </div>
      <label class="create-field">
        <span>条款正文</span>
        <textarea v-model="scanForm.clause" data-testid="scan-clause" rows="4" placeholder="第5条 付款方式：验收合格后30日内支付价款。" required></textarea>
      </label>
      <div class="page-actions">
        <button class="btn primary" data-testid="scan-submit" type="submit" :disabled="scanning">
          {{ scanning ? '判断中…' : '提交判断' }}
        </button>
        <span v-if="scanMessage" class="scan-message" data-testid="scan-message">{{ scanMessage }}</span>
      </div>
    </form>

    <div class="stat-row">
      <article v-for="item in stats" :key="item.label" class="stat-card">
        <span class="stat-label">{{ item.label }}</span>
        <strong class="stat-value">{{ item.value }}</strong>
      </article>
    </div>

    <p class="status-legend">
      <span v-for="item in statusSummary" :key="item.status" class="legend-item">
        {{ item.status }}：{{ item.count }}
      </span>
    </p>

    <form class="filter-bar" @submit.prevent="reload">
      <label v-for="field in filterFields" :key="field" class="filter-item">
        <span>{{ field }}</span>
        <input v-model="filters[field]" :data-testid="`filter-${field}`" :placeholder="`按${field}检索`" />
      </label>
      <button class="btn" data-testid="query" type="submit">查询</button>
      <button class="btn ghost" data-testid="reset" type="button" @click="resetFilters">重置条件</button>
    </form>

    <div class="table-scroll"><table class="data-table">
      <thead>
        <tr>
          <th v-for="column in meta.fields" :key="column">{{ column }}</th>
          <th>当前状态</th>
          <th>可执行动作</th>
        </tr>
      </thead>
      <tbody>
        <template v-for="row in rows" :key="String(row.id)">
          <tr :data-testid="`row-${row.id}`" :data-status="String(row.status)">
            <td v-for="column in meta.fields" :key="column">{{ row[column] ?? '—' }}</td>
            <td>{{ row.status }}</td>
            <td class="row-actions">
              <button
                v-for="action in meta.actions"
                :key="action"
                class="link"
                type="button"
                :data-testid="`action-${row.id}-${action}`"
                @click="runAction(action, row)"
              >
                {{ action }}
              </button>
              <button
                v-if="supportsDetermination"
                class="link"
                type="button"
                :data-testid="`detail-${row.id}`"
                @click="toggleDetail(row)"
              >
                {{ expandedId === row.id ? '收起判定' : '查看判定' }}
              </button>
            </td>
          </tr>
          <tr v-if="expandedId === row.id" :data-testid="`determination-${row.id}`">
            <td :colspan="meta.fields.length + 2">
              <div v-if="determinationFor(row)" class="determination">
                <p class="determination-head">
                  <strong>判定：{{ determinationFor(row)?.判定状态 }}</strong>
                  <span>交付事实：{{ determinationFor(row)?.交付事实?.交付事实摘要 }}</span>
                </p>
                <div v-for="clause in determinationFor(row)?.条款判定 || []" :key="clause.条款" class="clause-card">
                  <h4>{{ clause.条款 }} {{ clause.条款标题 }}</h4>
                  <dl>
                    <dt>条款判定</dt><dd>{{ clause.判定 }}（原条款仍有效：{{ validityLabel(clause['原条款仍有效']) }}）</dd>
                    <dt>判定依据</dt><dd>{{ clause.依据 }}</dd>
                    <dt>采用来源</dt><dd>{{ clause.采用来源编号 }}</dd>
                    <dt>付款期限</dt><dd>{{ clause.付款期限 || '—' }}</dd>
                    <dt>验收日期</dt><dd>{{ clause.验收日期 || '—' }}</dd>
                    <dt>采用文本</dt><dd class="adopted-text">{{ clause.采用文本 }}</dd>
                  </dl>
                  <table v-if="clause.证据?.length" class="evidence-table">
                    <thead>
                      <tr><th>补充协议</th><th>签署日期</th><th>状态</th><th>适用范围</th><th>条件判定</th><th>文本快照</th></tr>
                    </thead>
                    <tbody>
                      <tr v-for="item in clause.证据" :key="item.登记编号">
                        <td>{{ item.登记编号 }}</td>
                        <td>{{ item.签署日期 }}</td>
                        <td>{{ item.状态 }}</td>
                        <td>{{ item.适用范围 }}</td>
                        <td>{{ item.条件判定说明 }}</td>
                        <td>{{ item.文本快照 }}</td>
                      </tr>
                    </tbody>
                  </table>
                </div>
                <details v-if="determinationFor(row)?.补充协议?.length">
                  <summary>登记时提交的补充协议正文</summary>
                  <ul>
                    <li v-for="item in determinationFor(row)?.补充协议" :key="item.登记编号">
                      <strong>{{ item.登记编号 }}</strong>（{{ item.状态 }}，{{ item.适用范围 }}）：{{ item.文本快照 }}
                    </li>
                  </ul>
                </details>
              </div>
              <div v-else class="empty-state">该记录没有判定快照</div>
            </td>
          </tr>
        </template>
        <tr v-if="!rows.length">
          <td :colspan="meta.fields.length + 2" class="empty-state">
            暂无{{ meta.name }}数据，可先登记{{ meta.entity }}
          </td>
        </tr>
      </tbody>
    </table></div>

    <div v-if="showCreate" class="modal-backdrop" data-testid="create-modal">
      <form class="modal" @submit.prevent="submitCreate">
        <h3>登记{{ meta.entity }}</h3>
        <label v-for="field in meta.fields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input v-model="createValues[field]" :data-testid="`create-${field}`" :required="meta.fields.slice(0, 3).includes(field)" />
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="showCreate = false">取消</button>
          <button class="btn primary" data-testid="submit-create" type="submit" :disabled="creating">
            {{ creating ? '提交中…' : '确认登记' }}
          </button>
        </div>
      </form>
    </div>

    <div v-if="inputAction" class="modal-backdrop" data-testid="action-modal">
      <form class="modal" @submit.prevent="submitActionInput">
        <h3>{{ inputAction.action }} · {{ meta.entity }} #{{ inputAction.row.id }}</h3>
        <p class="modal-hint">请填写已核实的交付事实；预测日期仅作参考，不能作为判定依据。</p>
        <label v-for="field in inputFields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input v-model="inputValues[field]" :data-testid="`input-${field}`" />
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="inputAction = null">取消</button>
          <button class="btn primary" data-testid="action-input-submit" type="submit" :disabled="acting">
            {{ acting ? '提交中…' : '确认提交' }}
          </button>
        </div>
        <p v-if="inputError" class="error-text" data-testid="action-input-error">{{ inputError }}</p>
      </form>
    </div>

    <footer class="page-foot">
      <span>共 {{ total }} 条{{ meta.name }}记录</span>
      <span v-if="errorMessage" class="error-text">{{ errorMessage }}</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  createEntry,
  downloadEntries,
  listEntries,
  moduleMeta,
  runAction as applyAction,
} from '@/api/backend-service'
import type { EntryRow } from '@/data/types'

type Determination = {
  判定状态: string
  交付事实: { 交付事实摘要: string; 已确认: boolean }
  条款判定: {
    条款: string
    条款标题: string
    判定: string
    原条款仍有效: boolean | null
    依据: string
    采用来源编号: string
    采用文本: string
    付款期限: string
    验收日期: string
    证据: { 登记编号: string; 签署日期: string; 状态: string; 适用范围: string; 条件判定说明: string; 文本快照: string }[]
  }[]
  补充协议: { 登记编号: string; 状态: string; 适用范围: string; 文本快照: string }[]
}

const props = defineProps<{ moduleKey: string }>()
const meta = moduleMeta(props.moduleKey)
const isScanner = meta.key === 'clause_scanner'
const supportsDetermination = ['clause_scanner', 'risk_entry'].includes(meta.key)
const rows = ref<EntryRow[]>([])
const total = ref(0)
const errorMessage = ref('')
const filters = ref<Record<string, string>>({})
const filterFields = meta.fields.slice(0, 3)
const showCreate = ref(false)
const creating = ref(false)
const createValues = ref<Record<string, string>>({})
const expandedId = ref<number | null>(null)

const scanForm = ref({ contract: '', amendments: '', clause: '', actualDate: '', forecastDate: '' })
const scanning = ref(false)
const scanMessage = ref('')
const inputAction = ref<{ action: string; row: EntryRow } | null>(null)
const inputValues = ref<Record<string, string>>({})
const inputError = ref('')
const acting = ref(false)
const inputFields = computed(() => inputAction.value ? meta.actionInputs?.[inputAction.value.action] ?? [] : [])

const stats = computed(() => [
  { label: meta.metrics[0], value: total.value },
  { label: meta.metrics[1], value: rows.value.filter((row) => row.status === meta.statuses[1]).length },
  {
    label: meta.metrics[2],
    value: rows.value.filter((row) => row.status === (meta.statuses.includes('已确认') ? '已确认' : meta.statuses[meta.statuses.length - 1])).length,
  },
])
const statusSummary = computed(() =>
  meta.statuses.map((status) => ({
    status,
    count: rows.value.filter((row) => String(row.status) === status).length,
  })),
)

function determinationFor(row: EntryRow): Determination | null {
  const raw = (row as Record<string, unknown>)._determination
  return raw && typeof raw === 'object' ? (raw as Determination) : null
}

function validityLabel(value: boolean | null): string {
  if (value === null) return '待核实'
  return value ? '是' : '否'
}

function resetFilters() {
  filters.value = {}
  void reload()
}

async function exportRows() {
  errorMessage.value = ''
  try {
    await downloadEntries(meta.key, filters.value)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '导出失败'
  }
}

function openCreate() {
  createValues.value = Object.fromEntries(meta.fields.map((field) => [field, '']))
  errorMessage.value = ''
  showCreate.value = true
}

async function submitCreate() {
  creating.value = true
  errorMessage.value = ''
  try {
    const result = await createEntry(meta.key, createValues.value)
    if (!result.ok) throw new Error(result.message)
    showCreate.value = false
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '登记失败'
  } finally {
    creating.value = false
  }
}

async function submitScan() {
  scanning.value = true
  scanMessage.value = ''
  errorMessage.value = ''
  try {
    const result = await createEntry(meta.key, {
      被扫合同: scanForm.value.contract,
      扫描范围: '全部条款',
      扫描结果: scanForm.value.clause,
      补充协议: scanForm.value.amendments,
      实际交付日期: scanForm.value.actualDate,
      预测交付日期: scanForm.value.forecastDate,
    })
    if (!result.ok) throw new Error(result.message)
    const entry = result.entry
    scanMessage.value = `已提交：${String(entry?.扫描结果 ?? '')}（${String(entry?.判定状态 ?? '')}）`
    await reload()
  } catch (error) {
    scanMessage.value = error instanceof Error ? error.message : '提交失败'
  } finally {
    scanning.value = false
  }
}

function toggleDetail(row: EntryRow) {
  expandedId.value = expandedId.value === Number(row.id) ? null : Number(row.id)
}

async function runAction(action: string, row: EntryRow) {
  errorMessage.value = ''
  const fields = meta.actionInputs?.[action]
  if (fields?.length) {
    inputAction.value = { action, row }
    inputValues.value = Object.fromEntries(fields.map((field) => [field, '']))
    inputError.value = ''
    return
  }
  try {
    const result = await applyAction(meta.key, Number(row.id), action)
    if (!result.ok) throw new Error(result.message)
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '操作失败'
  }
}

async function submitActionInput() {
  if (!inputAction.value) return
  acting.value = true
  inputError.value = ''
  try {
    const result = await applyAction(
      meta.key,
      Number(inputAction.value.row.id),
      inputAction.value.action,
      inputValues.value,
    )
    if (!result.ok) throw new Error(result.message)
    inputAction.value = null
    await reload()
  } catch (error) {
    inputError.value = error instanceof Error ? error.message : '操作失败'
  } finally {
    acting.value = false
  }
}

let requestNumber = 0
async function reload() {
  const current = ++requestNumber
  errorMessage.value = ''
  try {
    const payload = await listEntries(meta.key, filters.value)
    if (current !== requestNumber) return
    rows.value = payload.items
    total.value = payload.total
  } catch (error) {
    if (current === requestNumber) errorMessage.value = error instanceof Error ? error.message : '业务列表读取失败'
  }
}

onMounted(reload)
</script>
