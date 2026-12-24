import { describe, expect, it } from 'vitest'
import {
  addDocuments,
  applyJobs,
  EMPTY_WORK,
  failSubmits,
  filesToSubmit,
  openJobFile,
  queueFiles,
  removeFile,
  startJobs,
  updateFile,
  type WorkFile,
  type WorkState,
} from '@/lib/workFiles'
import { rulesFingerprint } from '@/lib/sorting'

const file = (key: string, patch: Partial<WorkFile> = {}): WorkFile => ({ key, name: `${key}.pdf`, documentId: `doc-${key}`, status: 'ready', ...patch })
const state = (...files: WorkFile[]): WorkState => ({ files, selected: files[0]?.key ?? null })

describe('上传', () => {
  const queued = queueFiles(EMPTY_WORK, [{ key: 'a', name: 'a.pdf' }, { key: 'b', name: 'b.pdf' }])

  it('先全部列出来并选中第一份，之后再加不抢选中', () => {
    expect(queued.files.map((item) => item.status)).toEqual(['uploading', 'uploading'])
    expect(queued.selected).toBe('a')
    expect(queueFiles(queued, [{ key: 'c', name: 'c.pdf' }]).selected).toBe('a')
  })

  it('成功和失败只改自己那一份', () => {
    const next = updateFile(updateFile(queued, 'a', { status: 'ready', documentId: 'd1' }), 'b', { status: 'upload-failed', error: '超时' })
    expect(next.files[0]).toMatchObject({ status: 'ready', documentId: 'd1' })
    expect(next.files[1]).toMatchObject({ status: 'upload-failed', error: '超时' })
  })
})

describe('已有文档', () => {
  it('同一份文档加两次只算一次', () => {
    const once = addDocuments(EMPTY_WORK, [{ documentId: 'd1', name: '一' }])
    expect(addDocuments(once, [{ documentId: 'd1', name: '一' }])).toBe(once)
    const more = addDocuments(once, [{ documentId: 'd1', name: '一' }, { documentId: 'd2', name: '二' }])
    expect(more.files.map((item) => item.documentId)).toEqual(['d1', 'd2'])
    expect(more.selected).toBe(more.files[1].key)
  })

  it('从任务记录打开时替换掉同一份文档', () => {
    const next = openJobFile(state(file('a'), file('b')), file('j', { documentId: 'doc-a', jobId: 'job-1', status: 'done' }))
    expect(next.files.map((item) => item.key)).toEqual(['b', 'j'])
    expect(next.selected).toBe('j')
  })
})

describe('移除', () => {
  it('移掉选中的就换一份，移掉别的不动选中', () => {
    const start = state(file('a'), file('b'))
    expect(removeFile(start, 'a').selected).toBe('b')
    expect(removeFile(start, 'b').selected).toBe('a')
    expect(removeFile(state(file('a')), 'a').selected).toBeNull()
  })
})

describe('任务', () => {
  it('提交后进入处理中，按任务状态更新', () => {
    const running = startJobs(state(file('a', { status: 'upload-failed', documentId: undefined }), file('b')), [{ documentId: 'doc-b', jobId: 'job-b' }], 't1')
    expect(running.selected).toBe('b')
    expect(running.files[1]).toMatchObject({ status: 'running', jobId: 'job-b', basis: 't1' })
    expect(applyJobs(running, [{ job_id: 'job-b', status: 'processing', error: null }])).toBe(running)
    expect(applyJobs(running, [{ job_id: 'job-b', status: 'completed', error: null }]).files[1].status).toBe('done')
    expect(applyJobs(running, [{ job_id: 'job-b', status: 'failed', error: '坏了' }]).files[1]).toMatchObject({ status: 'failed', error: '坏了' })
  })

  it('提交失败的标上原因，并丢掉上一次的任务', () => {
    const next = failSubmits(state(file('a', { status: 'done', jobId: 'old', basis: 't1' }), file('b')), [{ documentId: 'doc-a', error: '没提交上' }])
    expect(next.files[0]).toMatchObject({ status: 'failed', error: '没提交上' })
    expect(next.files[0].jobId).toBeUndefined()
    expect(next.files[1].status).toBe('ready')
  })
})

describe('filesToSubmit', () => {
  const keys = (files: WorkFile[], basis?: string) => filesToSubmit(files, basis).targets.map((item) => item.key)
  const done = file('done', { status: 'done', basis: 't1' })

  it('跳过没传上的、处理中的和这个模板已抽过的', () => {
    const files = [done, file('new'), file('bad', { status: 'failed', basis: 't1' }), file('busy', { status: 'running' }), file('up', { status: 'uploading', documentId: undefined })]
    expect(keys(files, 't1')).toEqual(['new', 'bad'])
    expect(filesToSubmit(files, 't1').rerun).toBe(false)
  })

  it('换了模板或不知道用过哪个模板的再抽', () => {
    expect(keys([done], 't2')).toEqual(['done'])
    expect(keys([file('old', { status: 'done' })], 't1')).toEqual(['old'])
    expect(filesToSubmit([done], 't2').rerun).toBe(false)
  })

  it('全都用这个模板抽过就整批重新抽取', () => {
    expect(filesToSubmit([done, file('two', { status: 'done', basis: 't1' })], 't1')).toMatchObject({ rerun: true, targets: [{ key: 'done' }, { key: 'two' }] })
    expect(filesToSubmit([done, file('busy', { status: 'running' })], 't1')).toEqual({ targets: [], rerun: false })
  })

  it('分类按规则指纹认：规则一样不重发，改一个字就重做', () => {
    const rules = { categories: [{ name: '合同', description: null }], instructions: null, max_pages: null }
    const basis = rulesFingerprint('classify', rules)
    const classified = file('c', { status: 'done', basis })
    expect(keys([classified, file('new')], rulesFingerprint('classify', { ...rules }))).toEqual(['new'])
    expect(keys([classified, file('new')], rulesFingerprint('classify', { ...rules, max_pages: 2 }))).toEqual(['c', 'new'])
  })
})
