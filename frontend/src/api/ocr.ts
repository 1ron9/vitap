import { authApi, mockMode } from '@/api/client'
import { api, getCredentials } from '@/shared/api'

export type OcrCandidate = {
  drug_id: string
  brand_name: string
  generic_name?: string | null
  strength?: string | null
  score: number
}

export type OcrItem = {
  id: string
  item_order: number
  extracted_name: string
  extracted_strength?: string | null
  extracted_dosage?: string | null
  frequency?: string | null
  duration_days?: number | null
  route?: string | null
  instructions?: string | null
  confidence?: number | null
  candidate_drug_id?: string | null
  candidates?: OcrCandidate[] | null
  resolution_status: string
}

export type OcrJob = { id: string; prescription_id: string; status: string; error?: { message: string }; items: OcrItem[] }
type Upload = { job_id: string; poll_after_seconds: number }

async function ensureRealSession(isGuest: boolean) {
  if (mockMode) throw new Error('OCR thật cần đặt VITE_USE_MOCK=false và khởi động lại frontend.')
  if (isGuest) {
    const { guest } = getCredentials()
    if (!guest) {
      const refreshToken = typeof window !== 'undefined' ? localStorage.getItem('vitap-refresh-token') : null
      if (refreshToken) {
        try {
          await authApi.refresh(refreshToken)
          return
        } catch {
          // Expired login session; create an explicitly consented guest session below.
        }
      }
      await authApi.guestSession({ consent_accepted: true, consent_version: 'guest-processing-v1' })
    }
    return
  }
  const { access } = getCredentials()
  if (!access) await authApi.refresh()
}

function sleep(ms: number, signal?: AbortSignal): Promise<void> {
  if (signal?.aborted) return Promise.reject(new DOMException('Aborted', 'AbortError'))
  return new Promise((resolve, reject) => {
    const onAbort = () => {
      clearTimeout(timer)
      reject(new DOMException('Aborted', 'AbortError'))
    }
    const timer = setTimeout(() => {
      signal?.removeEventListener('abort', onAbort)
      resolve()
    }, ms)
    signal?.addEventListener('abort', onAbort, { once: true })
  })
}

export async function processPrescriptionImage(
  file: File,
  isGuest: boolean,
  onStatus: (status: string) => void,
  signal?: AbortSignal,
): Promise<OcrJob> {
  await ensureRealSession(isGuest)
  if (signal?.aborted) throw new DOMException('Aborted', 'AbortError')
  const form = new FormData()
  form.append('image_file', file)
  const upload = await api<Upload>('/prescriptions/ocr', { method: 'POST', body: form, signal })
  const deadline = Date.now() + 5 * 60_000
  while (Date.now() < deadline) {
    await sleep(Math.max(1, upload.poll_after_seconds) * 1000, signal)
    const job = await api<OcrJob>(`/ocr-jobs/${upload.job_id}`, { signal })
    onStatus(job.status)
    if (job.status === 'COMPLETED') return job
    if (job.status === 'FAILED') throw new Error(job.error?.message || 'PaddleOCR không xử lý được ảnh này.')
  }
  throw new Error('Tác vụ OCR vẫn đang chạy sau 5 phút. Bạn có thể thử lại sau.')
}

export async function saveOcrReview(jobId: string, items: Array<{
  source_ocr_item_id?: string
  selected_drug_id?: string
  item_order: number
  extracted_name: string
  extracted_strength?: string
  extracted_dosage?: string
  frequency?: string
  duration_days?: number
  route?: string
  instructions?: string
  confidence?: number
  unresolved: boolean
}>) {
  if (mockMode) throw new Error('OCR thật cần đặt VITE_USE_MOCK=false và khởi động lại frontend.')
  return api<{ prescription_id: string; saved_items: number; status: string }>(`/ocr-jobs/${jobId}/review`, {
    method: 'POST', body: JSON.stringify({ items }),
  })
}

export type CatalogDrugHit = {
  id: string
  brand_name: string
  generic_name?: string | null
  strength?: string | null
  dosage_form?: string | null
}

export async function searchCatalogDrugs(query: string, signal?: AbortSignal): Promise<CatalogDrugHit[]> {
  if (mockMode || !query.trim()) return []
  const params = new URLSearchParams({ q: query.trim(), page_size: '15' })
  const page = await api<{ items: CatalogDrugHit[] }>(`/drugs?${params.toString()}`, { signal })
  const seen = new Set<string>()
  const unique: CatalogDrugHit[] = []
  for (const hit of page.items ?? []) {
    const key = [
      (hit.brand_name ?? '').trim().toLowerCase(),
      (hit.generic_name ?? '').trim().toLowerCase(),
      (hit.strength ?? '').trim().toLowerCase().replace(/\s+/g, ''),
    ].join('|')
    if (seen.has(key)) continue
    seen.add(key)
    unique.push(hit)
    if (unique.length >= 6) break
  }
  return unique
}

export async function savePrescription(prescriptionId: string) {
  if (mockMode) return null
  return api<{ id: string; status: string }>(`/prescriptions/${prescriptionId}/save`, {
    method: 'POST',
    body: JSON.stringify({}),
  })
}

export type InteractionReportApi = {
  pairs: Array<{
    selection_a: string
    selection_b: string
    status: string
    highest_severity?: string | null
    findings: Array<{
      severity: string
      description: string
      mechanism?: string | null
      recommendation?: string | null
      evidence_locator?: string | null
    }>
    sources?: Array<{
      id?: string
      source_name: string
      version?: string | null
      source_url?: string | null
    }>
  }>
}

export async function checkDrugInteractions(
  items: Array<{ selection_id: string; drug_id?: string; unresolved_name?: string }>,
): Promise<InteractionReportApi> {
  return api<InteractionReportApi>('/interactions/check', {
    method: 'POST',
    body: JSON.stringify({ items }),
  })
}
