import { describe, expect, it } from 'vitest'
import { confirm, useConfirmStore } from './confirmStore'

describe('确认框', () => {
  it('按用户的选择返回，并关掉', async () => {
    const answer = confirm({ title: '删除', confirmText: '删除' })
    expect(useConfirmStore.getState().request?.title).toBe('删除')
    useConfirmStore.getState().settle(true)
    expect(await answer).toBe(true)
    expect(useConfirmStore.getState().request).toBeNull()
  })

  it('前一个还没回答就来了新的，前一个按取消处理，不会一直等着', async () => {
    const first = confirm({ title: '一', confirmText: '好' })
    const second = confirm({ title: '二', confirmText: '好' })
    expect(await first).toBe(false)
    useConfirmStore.getState().settle(false)
    expect(await second).toBe(false)
  })
})
