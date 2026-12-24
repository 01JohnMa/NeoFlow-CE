import { isAxiosError } from 'axios'

type ApiErrorEnvelope = {
  response?: {
    status?: number
    data?: {
      detail?: string
      error?: string | { code?: string; message?: string; job_count?: number }
    }
  }
}

export function getApiErrorStatus(error: unknown): number | undefined {
  return (error as ApiErrorEnvelope | undefined)?.response?.status
}

/** 给报错加一句"下一步怎么办"：服务端 5xx 或连不上时，用户只能重试或找管理员。 */
export function getApiErrorHint(error: unknown): string | null {
  if (isAxiosError(error) && !error.response) return '无法连接服务，请检查网络后重试。'
  const status = getApiErrorStatus(error)
  if (status !== undefined && status >= 500) return '服务暂时出错，请稍后重试；反复出现请联系管理员并告知提交时间。'
  return null
}

/** 报错正文 + 下一步提示，用于页面内的红色提示条。 */
export function describeApiError(error: unknown, fallback: string): string {
  const message = getApiErrorMessage(error, fallback)
  const hint = getApiErrorHint(error)
  return hint ? `${message}。${hint}` : message
}

/** 受理解析时服务端返回的原因代码。 */
const REASON_TEXT: Record<string, string> = {
  input_overlaps_active_request: '所选文档里有正在解析的，等它完成后再提交',
  max_active_jobs_per_tenant: '进行中的任务已到上限，等一部分完成后再提交',
}

export function getApiErrorMessage(error: unknown, fallback: string): string {
  const data = (error as ApiErrorEnvelope | undefined)?.response?.data
  const message = data?.detail || data?.error
  return typeof message === 'string' && message.trim() ? REASON_TEXT[message] ?? message : fallback
}

export function getApiErrorDetail(
  error: unknown
): { code?: string; message?: string; job_count?: number } | undefined {
  const detail = (error as ApiErrorEnvelope | undefined)?.response?.data?.error
  return typeof detail === 'object' && detail !== null ? detail : undefined
}
