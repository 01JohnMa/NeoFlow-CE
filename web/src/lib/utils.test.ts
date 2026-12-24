import { describe, expect, it } from 'vitest'
import { getStatusText } from '@/lib/utils'

describe('document status helpers', () => {
  it('renders queued status text', () => {
    expect(getStatusText('queued')).toBe('排队中')
  })
})
