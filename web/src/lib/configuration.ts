import type { Configuration, ConfigurationStatus, ConfigurationType } from '@/types'

export const CONFIGURATION_STATUS_LABELS: Record<ConfigurationStatus, string> = {
  draft: '草稿',
  published: '已发布',
  archived: '已归档',
}

export const CONFIGURATION_TYPE_LABELS: Record<ConfigurationType, string> = {
  extract: '抽取',
  classify: '分类',
  split: '拆分',
  review: '审核',
  composite: '组合抽取',
}

/** 模板编码是调用接口用的内部标识，用户不填也不看；创建时自动生成。 */
export function generateTemplateCode(): string {
  const bytes = new Uint8Array(5)
  crypto.getRandomValues(bytes)
  return `tpl_${Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('')}`
}

export function configurationStatusTone(status: ConfigurationStatus): 'accent' | 'neutral' {
  return status === 'published' ? 'accent' : 'neutral'
}

export function pickPublishedExtractConfigurations(
  configurations: Configuration[],
): Configuration[] {
  return configurations.filter(
    (configuration) =>
      configuration.type === 'extract' &&
      configuration.status === 'published' &&
      !!configuration.code,
  )
}
