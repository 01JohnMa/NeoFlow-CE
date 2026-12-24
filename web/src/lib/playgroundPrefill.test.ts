import { describe, expect, it } from 'vitest'
import { readPlaygroundPrefill } from './playgroundPrefill'

function params(query: string): URLSearchParams {
  return new URLSearchParams(query)
}

describe('readPlaygroundPrefill', () => {
  it('读取 template 与 doc 参数', () => {
    expect(readPlaygroundPrefill(params('template=abc&doc=doc-1'))).toEqual({
      templateCode: 'abc',
      documentIds: ['doc-1'],
    })
  })

  it('只提供其中一个参数时另一个为 null', () => {
    expect(readPlaygroundPrefill(params('template=abc'))).toEqual({
      templateCode: 'abc',
      documentIds: [],
    })
    expect(readPlaygroundPrefill(params('doc=doc-1'))).toEqual({
      templateCode: null,
      documentIds: ['doc-1'],
    })
  })

  it('无参数时均为 null', () => {
    expect(readPlaygroundPrefill(params(''))).toEqual({
      templateCode: null,
      documentIds: [],
    })
  })

  it('空白值视为未提供', () => {
    expect(readPlaygroundPrefill(params('template=%20%20&doc=%20'))).toEqual({
      templateCode: null,
      documentIds: [],
    })
  })

  it('去除首尾空白', () => {
    expect(readPlaygroundPrefill(params('template=%20abc%20&doc=%20doc-1%20'))).toEqual({
      templateCode: 'abc',
      documentIds: ['doc-1'],
    })
  })

  it('读取多个 doc 参数，去掉空的和重复的', () => {
    expect(readPlaygroundPrefill(params('doc=a&doc=b&doc=%20&doc=a')).documentIds).toEqual(['a', 'b'])
  })

  it('读取逗号分开的 documents，最多 10 个，和 doc 合起来去重', () => {
    expect(readPlaygroundPrefill(params('doc=a&documents=b,%20a,,c')).documentIds).toEqual(['a', 'b', 'c'])
    const many = Array.from({ length: 12 }, (_, index) => `d${index}`).join(',')
    expect(readPlaygroundPrefill(params(`documents=${many}`)).documentIds).toHaveLength(10)
  })
})
