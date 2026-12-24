import { renderToStaticMarkup } from 'react-dom/server'
import { StaticRouter } from 'react-router-dom/server'
import { describe, expect, it, vi } from 'vitest'
import { CAPABILITIES } from '@/config/capabilities'
import { HomePage } from './HomePage'

const job = (id: string, capability: string) => ({ job_id: id, status: 'completed', stage: 'completed', created_at: '2026-12-01T00:00:00Z', document_ids: [id], execution_spec: { capability } })

vi.mock('@tanstack/react-query', () => ({
  useQuery: ({ queryKey }: { queryKey: string[] }) =>
    queryKey[0] === 'workbench-jobs' ? { data: [job('p1', 'parse'), job('e1', 'extract')], isLoading: false, isError: false } : { data: undefined },
}))
vi.mock('@/services/jobs', () => ({}))
vi.mock('@/hooks/useProfile', () => ({ useProfile: () => ({ profile: { tenant_id: 't' } }) }))
vi.mock('@/hooks/useJobLabels', () => ({ useJobLabels: () => ({ documentName: (id: string) => `文件-${id}`, templateName: () => null }) }))

const html = () => renderToStaticMarkup(<StaticRouter location="/"><HomePage /></StaticRouter>)

describe('工作台', () => {
  it('六项能力都有入口，不再直接开始抽取', () => {
    const page = html()
    expect(CAPABILITIES.map((item) => item.href)).toEqual(['/parse', '/extract', '/classify', '/split', '/review', '/compare'])
    expect(page.match(/<svg viewBox="0 0 560 196"/g)).toHaveLength(6)
    for (const { href } of CAPABILITIES) expect(page).toContain(`href="${href}"`)
    expect(page).not.toContain('按模板</label>')
    expect(page).not.toContain('开始抽取')
  })

  it('最近任务同时列出解析和抽取', () => {
    const rows = html().match(/<tr.*?<\/tr>/g) ?? []
    expect(rows).toHaveLength(2)
    expect(rows[0]).toContain('>解析</td>')
    expect(rows[1]).toContain('>抽取</td>')
  })
})
