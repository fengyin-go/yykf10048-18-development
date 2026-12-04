<template>
  <section class="page handover-page" data-testid="handover-view">
    <header class="page-head">
      <div>
        <h2>交接发布 · 分批发布单</h2>
        <p class="page-desc">
          值班组把复核过的线路配置（A→Q6、B→Q7）打包成同一份交接文件交给另一班；
          队列管理分别核实接收与停收，导入按单号幂等，接手沿原派发编号逐项核对。
        </p>
      </div>
      <div class="page-actions">
        <button class="btn" data-testid="ho-refresh" type="button" @click="reload">刷新数据</button>
      </div>
    </header>

    <div class="stat-row">
      <article class="stat-card"><span class="stat-label">分批发布单</span><strong class="stat-value">{{ orders.length }}</strong></article>
      <article class="stat-card"><span class="stat-label">发布项</span><strong class="stat-value">{{ totalItems }}</strong></article>
      <article class="stat-card"><span class="stat-label">队列实际回执</span><strong class="stat-value">{{ totalReceipts }}</strong></article>
      <article class="stat-card"><span class="stat-label">暂停接收队列</span><strong class="stat-value">{{ pausedQueues.length }}</strong></article>
    </div>

    <p v-if="message" class="ho-banner" :class="messageOk ? 'is-ok' : 'is-err'" data-testid="ho-message">{{ message }}</p>

    <section class="ho-card" data-testid="ho-queue-panel">
      <h3>队列接收状态（队列管理分别核实）</h3>
      <div class="table-scroll">
        <table class="data-table">
          <thead>
            <tr><th>队列</th><th>接收状态</th><th>容量 / 已受理</th><th>实际回执</th><th>运行态操作</th></tr>
          </thead>
          <tbody>
            <tr v-for="q in queues" :key="String(q['队列名称'])" :data-testid="`ho-queue-${q['队列名称']}`">
              <td>{{ q['队列名称'] }}</td>
              <td><span class="badge" :class="q.paused ? 'badge-bad' : 'badge-good'">{{ q['接收状态'] }}</span></td>
              <td>
                <template v-if="q['容量上限'] == null">未建档</template>
                <template v-else>{{ q['已受理数'] ?? 0 }} / {{ q['容量上限'] }}</template>
                <span v-if="q.capacity_available === false && q['容量上限'] != null" class="badge badge-warn">容量不可用</span>
              </td>
              <td>{{ q.actual_receipts ?? 0 }}</td>
              <td class="row-actions">
                <button class="link" type="button" :data-testid="`ho-pause-${q['队列名称']}`" @click="changeQueue(q, false)">暂停接收</button>
                <button class="link" type="button" :data-testid="`ho-resume-${q['队列名称']}`" @click="changeQueue(q, true)">恢复接收</button>
              </td>
            </tr>
            <tr v-if="!queues.length"><td colspan="5" class="empty-state">暂无队列，打包交接文件时会按目标队列自动建档。</td></tr>
          </tbody>
        </table>
      </div>
    </section>

    <section class="ho-card" data-testid="ho-package-panel">
      <h3>打包交接文件（把 A、B 的目标写成同一份发布单）</h3>
      <form class="ho-form" @submit.prevent="submitPackage">
        <label class="ho-field">
          <span>发布单号（可空，自动生成）</span>
          <input v-model="pkg.orderNo" data-testid="ho-pkg-order-no" placeholder="PUB-AB-001" />
        </label>
        <label class="ho-field ho-field-wide">
          <span>交接标题</span>
          <input v-model="pkg.title" data-testid="ho-pkg-title" placeholder="A/B 线路复核交接文件" />
        </label>
        <div class="ho-lines">
          <div v-for="(line, idx) in pkg.lines" :key="idx" class="ho-line">
            <input v-model="line.scope" :data-testid="`ho-pkg-scope-${idx}`" placeholder="业务范围，如 A" />
            <span class="ho-arrow">→</span>
            <input v-model="line.target" :data-testid="`ho-pkg-target-${idx}`" placeholder="原目标队列，如 Q6" />
            <button class="btn ghost" type="button" :data-testid="`ho-pkg-remove-${idx}`" @click="removeLine(idx)">移除</button>
          </div>
        </div>
        <div class="page-actions ho-form-actions">
          <button class="btn" type="button" data-testid="ho-fill-canonical" @click="fillCanonical">填入 A→Q6 / B→Q7</button>
          <button class="btn" type="button" data-testid="ho-add-line" @click="addLine">加一条发布项</button>
          <button class="btn primary" type="submit" data-testid="ho-package-submit" :disabled="busy">打包并核对原定去向</button>
        </div>
      </form>
      <pre v-if="lastPackage" class="ho-json" data-testid="ho-package-result">{{ formatJson(lastPackage.verification) }}</pre>
    </section>

    <section class="ho-card" data-testid="ho-orders-panel">
      <h3>分批发布单清单（重复导入只认逐项原受理结果）</h3>
      <div class="table-scroll">
        <table class="data-table">
          <thead>
            <tr><th>发布单号</th><th>标题</th><th>状态</th><th>发布项</th><th>已受理派发</th><th>办理</th></tr>
          </thead>
          <tbody>
            <tr v-for="o in orders" :key="String(o.order_no)" :data-testid="`ho-order-${o.order_no}`">
              <td class="ho-mono">{{ o.order_no }}</td>
              <td>{{ o.title }}</td>
              <td>{{ o.status }}</td>
              <td>{{ o.item_count }}</td>
              <td>{{ o.accepted_count }}</td>
              <td class="row-actions">
                <button class="link" type="button" :data-testid="`ho-expand-${o.order_no}`" @click="toggleExpand(o)">{{ expanded === o.order_no ? '收起发布清单' : '查看发布清单' }}</button>
                <button class="link" type="button" :data-testid="`ho-reimport-${o.order_no}`" @click="reimport(o)">重新导入核对</button>
                <button class="link" type="button" :data-testid="`ho-takeover-${o.order_no}`" @click="takeover(o)">请求接手</button>
                <button class="link" type="button" :data-testid="`ho-confirm-${o.order_no}`" @click="confirmOrder(o)">队列确认回写</button>
                <a class="link" :data-testid="`ho-file-${o.order_no}`" :href="handoverApi.handoverFileUrl(String(o.order_no))" target="_blank" rel="noreferrer">下载交接文件</a>
              </td>
            </tr>
            <tr v-if="!orders.length"><td colspan="6" class="empty-state">还没有交接文件，先在上方打包 A、B 线路。</td></tr>
          </tbody>
        </table>
      </div>

      <div v-if="expandedOrder" class="ho-detail" data-testid="ho-order-detail">
        <h4>发布清单 · 每项回执保留原目标队列与业务范围</h4>
        <div class="table-scroll">
          <table class="data-table">
            <thead>
              <tr><th>发布项编号 / 版本</th><th>业务范围</th><th>原目标队列</th><th>项状态</th><th>接收结果</th><th>逐项回执（派发编号 → 队列：接收编号）</th><th>重签</th></tr>
            </thead>
            <tbody>
              <tr v-for="it in expandedOrder.items" :key="String(it.item_no)" :data-testid="`ho-item-${it.item_no}`">
                <td>
                  <div class="ho-mono">{{ it.item_no }}</div>
                  <div class="ho-sub">v{{ it.version }}<span v-if="it.resigned_from">，重签自 {{ it.resigned_from }}</span></div>
                </td>
                <td>{{ it.scope }}</td>
                <td>{{ it.original_target_queue }}</td>
                <td>{{ it.status }}</td>
                <td>{{ it.receive_result?.state ?? '—' }}</td>
                <td>
                  <span v-for="a in (it.receive_result?.accepted ?? [])" :key="String(a.dispatch_no)" class="ho-chip">
                    {{ a.dispatch_no }} → {{ a.target_queue }}：{{ a.receipt_no }}<em v-if="a.supplemented">（编号已补交）</em>
                  </span>
                  <span v-if="!(it.receive_result?.accepted?.length)" class="ho-sub">暂无实际接收回执</span>
                </td>
                <td class="row-actions">
                  <button class="link" type="button" :data-testid="`ho-resign-${it.item_no}`" @click="resignItem(it)">重签发布项</button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </section>

    <section class="ho-grid">
      <div class="ho-card" data-testid="ho-dispatch-panel">
        <h3>值班工具带着交接文件办理</h3>
        <form class="ho-form" @submit.prevent="submitDispatch">
          <label class="ho-field">
            <span>发布单</span>
            <select v-model="op.orderNo" data-testid="ho-dispatch-order">
              <option value="">（不指定，按业务范围匹配最新发布项）</option>
              <option v-for="o in orders" :key="String(o.order_no)" :value="String(o.order_no)">{{ o.order_no }}</option>
            </select>
          </label>
          <label class="ho-field">
            <span>业务范围（A / B）</span>
            <input v-model="op.scope" list="ho-scope-list" data-testid="ho-dispatch-scope" placeholder="A" />
            <datalist id="ho-scope-list"><option v-for="s in scopeOptions" :key="s" :value="s" /></datalist>
          </label>
          <label class="ho-field">
            <span>派发编号（任务号，如 A2）</span>
            <input v-model="op.dispatchNo" data-testid="ho-dispatch-dn" placeholder="A2" required />
          </label>
          <label class="ho-field">
            <span>目标队列（留空则强制沿发布项原去向）</span>
            <input v-model="op.target" data-testid="ho-dispatch-target" placeholder="Q6" />
          </label>
          <button class="btn primary" type="submit" data-testid="ho-dispatch-submit" :disabled="busy">办理投递</button>
        </form>
      </div>

      <div class="ho-card" data-testid="ho-incident-panel">
        <h3>旧工具收件 / 补交实际接收编号</h3>
        <form class="ho-form" @submit.prevent="submitIntake">
          <label class="ho-field">
            <span>提交到队列</span>
            <select v-model="intake.queue" data-testid="ho-intake-queue">
              <option v-for="q in queues" :key="String(q['队列名称'])" :value="String(q['队列名称'])">{{ q['队列名称'] }}</option>
            </select>
          </label>
          <label class="ho-field">
            <span>业务范围</span>
            <input v-model="intake.scope" data-testid="ho-intake-scope" placeholder="A" />
          </label>
          <label class="ho-field">
            <span>派发编号（如 A1，回包丢失也靠它核对）</span>
            <input v-model="intake.dispatchNo" data-testid="ho-intake-dn" placeholder="A1" required />
          </label>
          <button class="btn" type="submit" data-testid="ho-intake-submit" :disabled="busy">旧工具提交 · 队列收件</button>
        </form>
        <hr class="ho-hr" />
        <form class="ho-form" @submit.prevent="submitSupplement">
          <label class="ho-field">
            <span>派发编号</span>
            <input v-model="supp.dn" data-testid="ho-supp-dn" placeholder="A1" required />
          </label>
          <label class="ho-field">
            <span>原工具补交的实际接收编号</span>
            <input v-model="supp.receiptNo" data-testid="ho-supp-no" placeholder="可填队列接收编号或旧工具编号" />
          </label>
          <button class="btn" type="submit" data-testid="ho-supp-submit" :disabled="busy">补交并核对旧依据</button>
        </form>
      </div>

      <div class="ho-card" data-testid="ho-lease-check-panel">
        <h3>登记租约前读取入队确认</h3>
        <form class="ho-form" @submit.prevent="lookupConfirmation">
          <label class="ho-field">
            <span>沿原派发编号核对</span>
            <input v-model="check.dn" data-testid="ho-check-dn" placeholder="A1" />
          </label>
          <button class="btn" type="submit" data-testid="ho-check-submit" :disabled="busy">读取确认</button>
        </form>
        <div v-if="check.result" class="ho-confirm" :class="check.result.enqueued ? 'is-ok' : 'is-err'" data-testid="ho-check-result">
          <strong>{{ check.result.入队核验 }}</strong>
          <span>：{{ check.result.message }}</span>
          <div v-if="check.result.receipt" class="ho-sub">
            接收编号 {{ check.result.receipt.receipt_no }}；原目标队列 {{ check.result.original_target_queue }}；业务范围 {{ check.result.scope }}
          </div>
        </div>
      </div>
    </section>

    <section v-if="lastDetail" class="ho-card" data-testid="ho-last-panel">
      <h3>最近一次操作返回</h3>
      <pre class="ho-json" data-testid="ho-last-detail">{{ lastDetail }}</pre>
    </section>

    <footer class="page-foot">
      <span>能力链：打包交接文件 → 导入/接手幂等核对 → 队列确认回写 → 租约读取确认 → 补交编号 → 重签发布项办理新任务</span>
      <span v-if="errorMessage" class="error-text" data-testid="ho-error">{{ errorMessage }}</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import { handoverApi } from '@/api/handover-api'

type Row = Record<string, any>

const orders = ref<Row[]>([])
const queues = ref<Row[]>([])
const expanded = ref('')
const expandedOrder = ref<Row | null>(null)
const busy = ref(false)
const message = ref('')
const messageOk = ref(true)
const errorMessage = ref('')
const lastDetail = ref('')
const lastPackage = ref<Row | null>(null)

const pkg = ref<{ orderNo: string; title: string; lines: { scope: string; target: string }[] }>({
  orderNo: '',
  title: '',
  lines: [
    { scope: 'A', target: 'Q6' },
    { scope: 'B', target: 'Q7' },
  ],
})
const op = ref({ orderNo: '', scope: 'A', dispatchNo: '', target: '' })
const intake = ref({ queue: 'Q6', scope: 'A', dispatchNo: '' })
const supp = ref({ dn: '', receiptNo: '' })
const check = ref<{ dn: string; result: Row | null }>({ dn: '', result: null })

const totalItems = computed(() => orders.value.reduce((sum, o) => sum + Number(o.item_count ?? 0), 0))
const totalReceipts = computed(() => queues.value.reduce((sum, q) => sum + Number(q.actual_receipts ?? 0), 0))
const pausedQueues = computed(() => queues.value.filter((q) => q.paused))
const scopeOptions = computed(() => {
  const set = new Set<string>()
  for (const o of orders.value) {
    for (const it of (o.items ?? []) as Row[]) {
      if (it.scope) set.add(String(it.scope))
    }
  }
  return [...set]
})

function formatJson(value: unknown): string {
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}

function announce(text: string, ok = true) {
  message.value = text
  messageOk.value = ok
}

function showDetail(result: unknown) {
  lastDetail.value = formatJson(result).slice(0, 8000)
}

async function reload() {
  errorMessage.value = ''
  try {
    const [overview, orderPage, queuePage] = await Promise.all([
      handoverApi.overview(),
      handoverApi.listOrders(),
      handoverApi.queueStatus(),
    ])
    orders.value = orderPage.items ?? []
    queues.value = queuePage.items ?? []
    if (expanded.value) {
      const detail = await handoverApi.getOrder(expanded.value)
      expandedOrder.value = detail.order
    }
    void overview
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '交接数据读取失败'
  }
}

function addLine() {
  pkg.value.lines.push({ scope: '', target: '' })
}

function removeLine(idx: number) {
  pkg.value.lines.splice(idx, 1)
}

function fillCanonical() {
  pkg.value.lines = [
    { scope: 'A', target: 'Q6' },
    { scope: 'B', target: 'Q7' },
  ]
}

async function runAction(handler: () => Promise<Row>, successMessage?: (r: Row) => string) {
  busy.value = true
  errorMessage.value = ''
  try {
    const result = await handler()
    showDetail(result)
    if (typeof result.ok === 'boolean') {
      announce(successMessage ? successMessage(result) : String(result.message ?? '操作完成'), result.ok)
    }
    await reload()
    return result
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '操作失败'
    announce(errorMessage.value, false)
    return null
  } finally {
    busy.value = false
  }
}

async function submitPackage() {
  const lines = pkg.value.lines
    .map((l) => ({ scope: l.scope.trim(), target_queue: l.target.trim() }))
    .filter((l) => l.scope && l.target_queue)
  if (!lines.length) {
    announce('请至少填写一条发布项（业务范围与原目标队列）', false)
    return
  }
  const result = await runAction(
    () => handoverApi.packageOrder({
      order_no: pkg.value.orderNo.trim() || undefined,
      title: pkg.value.title.trim() || undefined,
      items: lines,
    }),
    (r) => String(r.message ?? '交接文件已打包'),
  )
  if (result && result.ok) {
    lastPackage.value = result
    expanded.value = String(result.order_no)
    const detail = await handoverApi.getOrder(String(result.order_no))
    expandedOrder.value = detail.order
  }
}

async function toggleExpand(o: Row) {
  const no = String(o.order_no)
  if (expanded.value === no) {
    expanded.value = ''
    expandedOrder.value = null
    return
  }
  expanded.value = no
  try {
    const detail = await handoverApi.getOrder(no)
    expandedOrder.value = detail.order
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '发布清单读取失败'
  }
}

async function reimport(o: Row) {
  const items = ((o.items ?? []) as Row[]).map((it) => ({
    scope: it.scope,
    target_queue: it.original_target_queue,
  }))
  await runAction(
    () => handoverApi.importOrder({ order_no: o.order_no, items }),
    (r) => String(r.message ?? '导入完成'),
  )
}

async function takeover(o: Row) {
  await runAction(
    () => handoverApi.takeover(String(o.order_no), []),
    (r) => String(r.message ?? '接手核对完成'),
  )
}

async function confirmOrder(o: Row) {
  await runAction(
    () => handoverApi.queueConfirm(String(o.order_no)),
    (r) => String(r.message ?? '队列确认完成'),
  )
}

async function changeQueue(q: Row, resume: boolean) {
  const name = String(q['队列名称'])
  await runAction(
    () => (resume ? handoverApi.resumeQueue(name) : handoverApi.pauseQueue(name)),
    (r) => String(r.message ?? (resume ? '已恢复接收' : '已暂停接收')),
  )
}

async function resignItem(it: Row) {
  const orderNo = expandedOrder.value ? String(expandedOrder.value.order_no) : String(it.order_no ?? '')
  await runAction(
    () => handoverApi.resignItem(String(it.item_no), { order_no: orderNo, scope: it.scope }),
    (r) => String(r.message ?? '发布项已重签'),
  )
}

async function submitDispatch() {
  if (!op.value.dispatchNo.trim()) {
    announce('请填写派发编号', false)
    return
  }
  await runAction(
    () => handoverApi.dispatch({
      order_no: op.value.orderNo || undefined,
      scope: op.value.scope || undefined,
      dispatch_no: op.value.dispatchNo.trim(),
      target_queue: op.value.target.trim() || undefined,
    }),
    (r) => String(r.message ?? '办理完成'),
  )
}

async function submitIntake() {
  if (!intake.value.dispatchNo.trim()) {
    announce('请填写派发编号', false)
    return
  }
  await runAction(
    () => handoverApi.intake({
      queue: intake.value.queue,
      scope: intake.value.scope || undefined,
      dispatch_no: intake.value.dispatchNo.trim(),
      source: '旧工具',
    }),
    (r) => String(r.message ?? '队列已收件'),
  )
}

async function submitSupplement() {
  if (!supp.value.dn.trim()) {
    announce('请填写派发编号', false)
    return
  }
  await runAction(
    () => handoverApi.supplement({
      dispatch_no: supp.value.dn.trim(),
      receipt_no: supp.value.receiptNo.trim() || undefined,
    }),
    (r) => String(r.message ?? '补交完成'),
  )
}

async function lookupConfirmation() {
  if (!check.value.dn.trim()) {
    announce('请填写要核对的派发编号', false)
    return
  }
  busy.value = true
  errorMessage.value = ''
  try {
    const result = await handoverApi.confirmation(check.value.dn.trim())
    check.value.result = result.confirmation
    showDetail(result)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '确认读取失败'
  } finally {
    busy.value = false
  }
}

onMounted(reload)
</script>

<style scoped>
.ho-card {
  background: #fff;
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 16px 18px;
  margin: 14px 0;
}
.ho-card h3 {
  margin: 0 0 12px;
  font-size: 16px;
  color: #344e40;
}
.ho-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(320px, 1fr));
  gap: 14px;
}
.ho-grid .ho-card {
  margin: 0 0 14px;
}
.ho-form {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  align-items: flex-end;
}
.ho-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 12px;
  color: var(--muted);
  flex: 1 1 180px;
  min-width: 160px;
}
.ho-field-wide {
  flex-basis: 260px;
}
.ho-field input,
.ho-field select {
  font: inherit;
  border: 1px solid #9eafa4;
  border-radius: 6px;
  padding: 8px;
  background: #fff;
  color: #192e27;
}
.ho-lines {
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.ho-line {
  display: flex;
  align-items: center;
  gap: 8px;
}
.ho-line input {
  flex: 1;
  min-width: 0;
  font: inherit;
  border: 1px solid #9eafa4;
  border-radius: 6px;
  padding: 8px;
}
.ho-arrow {
  color: var(--muted);
}
.ho-form-actions {
  width: 100%;
  justify-content: flex-end;
}
.ho-banner {
  border-radius: 8px;
  padding: 10px 14px;
  font-size: 13px;
  margin: 10px 0;
  border: 1px solid;
}
.ho-banner.is-ok {
  background: #e9f5ec;
  border-color: #9cc7a8;
  color: #1d5c34;
}
.ho-banner.is-err {
  background: #fdecea;
  border-color: #f1b0a8;
  color: #9b2c20;
}
.badge {
  display: inline-block;
  padding: 2px 10px;
  border-radius: 999px;
  font-size: 12px;
  white-space: nowrap;
}
.badge-good {
  background: #e3f2e8;
  color: #1d6b3a;
}
.badge-bad {
  background: #fdecea;
  color: #9b2c20;
}
.badge-warn {
  background: #fff4e0;
  color: #8a5a12;
  margin-left: 6px;
}
.ho-mono {
  font-family: 'IBM Plex Mono', monospace;
  font-size: 12px;
}
.ho-sub {
  color: var(--muted);
  font-size: 12px;
}
.ho-chip {
  display: inline-block;
  background: #eef4ef;
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 2px 8px;
  margin: 2px 4px 2px 0;
  font-size: 12px;
}
.ho-chip em {
  color: #8a5a12;
  font-style: normal;
}
.ho-detail {
  margin-top: 14px;
}
.ho-detail h4 {
  margin: 0 0 8px;
  font-size: 14px;
}
.ho-json {
  background: #1e293b;
  color: #dbe7e0;
  border-radius: 8px;
  padding: 12px;
  font-size: 12px;
  line-height: 1.5;
  max-height: 360px;
  overflow: auto;
  white-space: pre-wrap;
  word-break: break-all;
  margin: 12px 0 0;
}
.ho-confirm {
  margin-top: 12px;
  border-radius: 8px;
  padding: 10px 12px;
  font-size: 13px;
  border: 1px solid;
}
.ho-confirm.is-ok {
  background: #e9f5ec;
  border-color: #9cc7a8;
  color: #1d5c34;
}
.ho-confirm.is-err {
  background: #fdecea;
  border-color: #f1b0a8;
  color: #9b2c20;
}
.ho-hr {
  border: none;
  border-top: 1px solid var(--border);
  margin: 14px 0;
}
@media (max-width: 720px) {
  .ho-line {
    flex-wrap: wrap;
  }
  .ho-line input {
    flex-basis: 100%;
  }
}
</style>
