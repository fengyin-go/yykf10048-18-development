/** 值班交接·分批发布单接口封装：所有路径都在 /api 下，由 vite 代理到后端。 */
import { request } from './client'

export type HoResult = Record<string, any>

async function send<T = HoResult>(path: string, init?: RequestInit): Promise<T> {
  const response = await request(path, init)
  const payload = (await response.json().catch(() => ({}))) as T & { detail?: string }
  if (!response.ok) {
    throw new Error(payload.detail || `接口返回 ${response.status}`)
  }
  return payload
}

function post(path: string, body: Record<string, unknown> = {}): Promise<HoResult> {
  return send(path, { method: 'POST', body: JSON.stringify(body) })
}

export const handoverApi = {
  overview: () => send<HoResult>('/api/handover/overview'),
  listOrders: () => send<{ items: HoResult[]; total: number }>('/api/handover/orders'),
  getOrder: (orderNo: string) =>
    send<{ ok: boolean; order: HoResult }>(`/api/handover/orders/${encodeURIComponent(orderNo)}`),
  listReceipts: (dispatchNo?: string) =>
    send<{ items: HoResult[]; total: number }>(
      `/api/handover/receipts${dispatchNo ? `?dispatch_no=${encodeURIComponent(dispatchNo)}` : ''}`,
    ),
  queueStatus: () => send<{ items: HoResult[]; total: number }>('/api/handover/queues'),
  confirmation: (dispatchNo: string) =>
    send<{ ok: boolean; confirmation: HoResult }>(
      `/api/handover/confirmations/${encodeURIComponent(dispatchNo)}`,
    ),
  packageOrder: (payload: Record<string, unknown>) => post('/api/handover/packages', payload),
  importOrder: (payload: Record<string, unknown>) => post('/api/handover/import', payload),
  takeover: (orderNo: string, tasks: unknown[] = []) =>
    post(`/api/handover/orders/${encodeURIComponent(orderNo)}/takeover`, { tasks }),
  queueConfirm: (orderNo: string) =>
    post(`/api/handover/orders/${encodeURIComponent(orderNo)}/queue-confirm`, {}),
  dispatch: (payload: Record<string, unknown>) => post('/api/handover/dispatch', payload),
  intake: (payload: Record<string, unknown>) => post('/api/handover/intake', payload),
  supplement: (payload: Record<string, unknown>) =>
    post('/api/handover/receipts/supplement', payload),
  resignItem: (itemRef: string, payload: Record<string, unknown>) =>
    post(`/api/handover/items/${encodeURIComponent(itemRef)}/resign`, payload),
  pauseQueue: (name: string, remark = '') =>
    post(`/api/queue/${encodeURIComponent(name)}/pause`, { remark }),
  resumeQueue: (name: string, remark = '') =>
    post(`/api/queue/${encodeURIComponent(name)}/resume`, { remark }),
  handoverFileUrl: (orderNo: string) =>
    `/api/handover/orders/${encodeURIComponent(orderNo)}/file`,
}
