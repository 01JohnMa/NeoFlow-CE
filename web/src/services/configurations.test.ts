import { beforeEach, describe, expect, it, vi } from 'vitest'

const apiMock = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  delete: vi.fn(),
}))

vi.mock('./api', () => ({ api: apiMock }))

import * as configurationsApi from './configurations'

describe('configurations service', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('按租户过滤列出配置', async () => {
    apiMock.get.mockResolvedValue({ data: [{ id: 'config-1' }] })

    const result = await configurationsApi.listConfigurations({ tenant_id: 'tenant-1' })

    expect(apiMock.get).toHaveBeenCalledWith('/admin/configurations', {
      params: { tenant_id: 'tenant-1' },
    })
    expect(result).toEqual([{ id: 'config-1' }])
  })

  it('普通用户读取本租户已发布抽取配置', async () => {
    const configurations = [{ id: 'config-1', name: '立项基本信息', code: 'project_info' }]
    apiMock.get.mockResolvedValueOnce({ data: configurations })

    expect(await configurationsApi.listMyPublishedExtractConfigurations()).toEqual(configurations)
    expect(apiMock.get).toHaveBeenCalledWith('/tenants/me/templates')
  })

  it('读取选中配置的字段定义', async () => {
    const definition = { data_schema: { type: 'object', properties: { protocol_no: { type: 'string' } } } }
    apiMock.get.mockResolvedValueOnce({ data: definition })

    expect(await configurationsApi.getMyExtractConfiguration('project/info')).toEqual(definition)
    expect(apiMock.get).toHaveBeenCalledWith('/tenants/me/templates/project%2Finfo')
  })

  it('创建配置并解包 data', async () => {
    apiMock.post.mockResolvedValue({ data: { success: true, data: { id: 'config-1' } } })

    const result = await configurationsApi.createConfiguration({
      name: '检测报告',
      tenant_id: 'tenant-1',
    })

    expect(apiMock.post).toHaveBeenCalledWith('/admin/configurations', {
      name: '检测报告',
      tenant_id: 'tenant-1',
    })
    expect(result).toEqual({ id: 'config-1' })
  })

  it('更新配置 definition 并解包 data', async () => {
    apiMock.put.mockResolvedValue({
      data: { success: true, data: { id: 'config-1', status: 'draft' } },
    })

    const result = await configurationsApi.updateConfiguration('config-1', {
      definition: { fields: [] },
    })

    expect(apiMock.put).toHaveBeenCalledWith('/admin/configurations/config-1', {
      definition: { fields: [] },
    })
    expect(result).toEqual({ id: 'config-1', status: 'draft' })
  })

  it('发布配置返回 configuration 与 revision', async () => {
    const payload = {
      success: true,
      data: {
        configuration: { id: 'config-1', status: 'published' },
        revision: { id: 'revision-1', revision_number: 2 },
      },
    }
    apiMock.post.mockResolvedValue({ data: payload })

    const result = await configurationsApi.publishConfiguration('config-1')

    expect(apiMock.post).toHaveBeenCalledWith('/admin/configurations/config-1/publish')
    expect(result.configuration.status).toBe('published')
    expect(result.revision.revision_number).toBe(2)
  })

  it('归档配置并解包 data', async () => {
    apiMock.post.mockResolvedValue({
      data: { success: true, data: { id: 'config-1', status: 'archived' } },
    })

    const result = await configurationsApi.archiveConfiguration('config-1')

    expect(apiMock.post).toHaveBeenCalledWith('/admin/configurations/config-1/archive')
    expect(result.status).toBe('archived')
  })

  it('默认删除配置不带 force 参数', async () => {
    apiMock.delete.mockResolvedValue({
      data: { success: true, data: { configuration_id: 'config-1', deleted: true, detached_job_count: 0 } },
    })

    const result = await configurationsApi.deleteConfiguration('config-1')

    expect(apiMock.delete).toHaveBeenCalledWith('/admin/configurations/config-1', {
      params: undefined,
    })
    expect(result.deleted).toBe(true)
    expect(result.detached_job_count).toBe(0)
  })

  it('强制删除携带 force 参数', async () => {
    apiMock.delete.mockResolvedValue({
      data: {
        success: true,
        data: { configuration_id: 'config-1', deleted: true, detached_job_count: 3 },
      },
    })

    const result = await configurationsApi.deleteConfiguration('config-1', true)

    expect(apiMock.delete).toHaveBeenCalledWith('/admin/configurations/config-1', {
      params: { force: true },
    })
    expect(result.detached_job_count).toBe(3)
  })

  it('列出与读取修订', async () => {
    apiMock.get.mockResolvedValueOnce({ data: [{ id: 'revision-1' }] })
    const revisions = await configurationsApi.listRevisions('config-1')
    expect(apiMock.get).toHaveBeenCalledWith('/admin/configurations/config-1/revisions')
    expect(revisions).toEqual([{ id: 'revision-1' }])

    apiMock.get.mockResolvedValueOnce({ data: { id: 'revision-1' } })
    const revision = await configurationsApi.getRevision('config-1', 'revision-1')
    expect(apiMock.get).toHaveBeenCalledWith(
      '/admin/configurations/config-1/revisions/revision-1',
    )
    expect(revision).toEqual({ id: 'revision-1' })
  })
})
