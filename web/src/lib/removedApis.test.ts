import { readdirSync, readFileSync, statSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, it } from 'vitest'

const BANNED = [
  '/extract/field-candidates',
  '/extract/quality-reports',
  'services/fieldReview',
  'lib/fieldReview',
  '/extract/jobs/',
]

function sourceFiles(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name)
    if (statSync(path).isDirectory()) return sourceFiles(path)
    if (!/\.(ts|tsx)$/.test(name) || name.endsWith('.test.ts') || name.endsWith('.test.tsx')) return []
    return [path]
  })
}

describe('已删除的字段复核接口', () => {
  it('前端源码不再请求字段候选或质量报告', () => {
    const hits = sourceFiles(join(process.cwd(), 'src')).flatMap((file) => {
      const text = readFileSync(file, 'utf8')
      return BANNED.filter((token) => text.includes(token)).map((token) => `${file} 含 ${token}`)
    })
    expect(hits).toEqual([])
  })
})
