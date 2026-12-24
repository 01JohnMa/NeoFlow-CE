/** 能力页左侧那组文件的状态变化。 */
import type { ProcessingJob } from '@/types'

export type WorkFileStatus = 'uploading' | 'upload-failed' | 'ready' | 'running' | 'done' | 'failed'

export interface WorkFile {
  key: string
  name: string
  documentId?: string
  status: WorkFileStatus
  jobId?: string
  error?: string
  /** 提交时用的模板或规则指纹；从任务记录打开的可能不知道。 */
  basis?: string
}

export interface WorkState {
  files: WorkFile[]
  selected: string | null
}

export const EMPTY_WORK: WorkState = { files: [], selected: null }

export function jobFileStatus(status: string): WorkFileStatus {
  if (status === 'completed') return 'done'
  if (status === 'failed') return 'failed'
  return 'running'
}

export function queueFiles(state: WorkState, queued: Pick<WorkFile, 'key' | 'name'>[]): WorkState {
  if (!queued.length) return state
  return {
    files: [...state.files, ...queued.map(({ key, name }) => ({ key, name, status: 'uploading' as const }))],
    selected: state.selected ?? queued[0].key,
  }
}

export function updateFile(state: WorkState, key: string, patch: Partial<WorkFile>): WorkState {
  return { ...state, files: state.files.map((file) => (file.key === key ? { ...file, ...patch } : file)) }
}

/** 加已有文档：已经在列表里的忽略，选中新加的第一份。 */
export function addDocuments(state: WorkState, documents: { documentId: string; name: string }[]): WorkState {
  const present = new Set(state.files.map((file) => file.documentId))
  const added: WorkFile[] = documents
    .filter((doc) => !present.has(doc.documentId))
    .map((doc) => ({ key: `doc-${doc.documentId}`, name: doc.name, documentId: doc.documentId, status: 'ready' }))
  return added.length ? { files: [...state.files, ...added], selected: added[0].key } : state
}

/** 从任务记录打开：同一份文档换成带任务的这一条。 */
export function openJobFile(state: WorkState, file: WorkFile): WorkState {
  return { files: [...state.files.filter((item) => item.documentId !== file.documentId), file], selected: file.key }
}

export function removeFile(state: WorkState, key: string): WorkState {
  const files = state.files.filter((file) => file.key !== key)
  return { files, selected: state.selected === key ? files[0]?.key ?? null : state.selected }
}

/** 提交成功：换上新任务；选中项不在这批里就选第一个提交的。 */
export function startJobs(state: WorkState, submitted: { documentId: string; jobId: string }[], basis?: string): WorkState {
  const jobs = new Map(submitted.map((item) => [item.documentId, item.jobId]))
  const files = state.files.map((file) => {
    const jobId = file.documentId ? jobs.get(file.documentId) : undefined
    return jobId ? { ...file, jobId, basis, status: 'running' as const, error: undefined } : file
  })
  const started = files.filter((file) => file.documentId && jobs.has(file.documentId))
  const keep = !started.length || started.some((file) => file.key === state.selected)
  return { files, selected: keep ? state.selected : started[0].key }
}

/** 提交失败：旧任务一并去掉，免得把上一次的结果当成这一次的。 */
export function failSubmits(state: WorkState, failed: { documentId: string; error: string }[]): WorkState {
  const errors = new Map(failed.map((item) => [item.documentId, item.error]))
  return {
    ...state,
    files: state.files.map((file) => {
      const error = file.documentId ? errors.get(file.documentId) : undefined
      return error ? { ...file, status: 'failed' as const, error, jobId: undefined, basis: undefined } : file
    }),
  }
}

/** 没有变化时原样返回，轮询不引起重绘。 */
export function applyJobs(state: WorkState, jobs: Pick<ProcessingJob, 'job_id' | 'status' | 'error'>[]): WorkState {
  let changed = false
  const files = state.files.map((file) => {
    const job = jobs.find((item) => item.job_id === file.jobId)
    if (!job) return file
    const status = jobFileStatus(job.status)
    const error = job.error || undefined
    if (status === file.status && error === file.error) return file
    changed = true
    return { ...file, status, error }
  })
  return changed ? { ...state, files } : state
}

/** 要提交哪些：还没成功过的、换了模板或规则的；全都按这一套做过了就整批重来（rerun）。 */
export function filesToSubmit(files: WorkFile[], basis?: string): { targets: WorkFile[]; rerun: boolean } {
  const ready = files.filter((file) => file.documentId)
  const done = (file: WorkFile) => file.status === 'done' && !!basis && file.basis === basis
  const rerun = ready.length > 0 && ready.every(done)
  return { targets: rerun ? ready : ready.filter((file) => file.status !== 'running' && !done(file)), rerun }
}
