import { AxiosError, AxiosHeaders } from 'axios'
import { describe, expect, it } from 'vitest'
import { describeApiError, getApiErrorHint } from './apiError'

function responseError(status: number, detail: string) {
  const config = { headers: new AxiosHeaders() }
  return new AxiosError('failed', 'ERR_BAD_RESPONSE', config, null, {
    status,
    statusText: '',
    headers: {},
    config,
    data: { detail },
  })
}

describe('API 错误提示', () => {
  it('连不上服务时提示检查网络', () => {
    const error = new AxiosError('Network Error', 'ERR_NETWORK')
    expect(getApiErrorHint(error)).toContain('检查网络')
    expect(describeApiError(error, '提交解析失败')).toBe('提交解析失败。无法连接服务，请检查网络后重试。')
  })

  it('5xx 提示稍后重试或联系管理员，保留服务端给出的原因', () => {
    const error = responseError(500, '内部服务器错误')
    expect(describeApiError(error, '提交解析失败')).toBe('内部服务器错误。服务暂时出错，请稍后重试；反复出现请联系管理员并告知提交时间。')
  })

  it('受理原因代码换成人话', () => {
    expect(describeApiError(responseError(409, 'input_overlaps_active_request'), '批量解析失败')).toBe('所选文档里有正在解析的，等它完成后再提交')
  })

  it('4xx 不追加提示，沿用服务端原因', () => {
    const error = responseError(409, '文档正在处理中，暂不能删除')
    expect(getApiErrorHint(error)).toBeNull()
    expect(describeApiError(error, '删除失败')).toBe('文档正在处理中，暂不能删除')
  })
})
