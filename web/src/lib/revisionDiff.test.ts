import { describe, expect, it } from 'vitest'
import { alignLines } from './revisionDiff'

describe('alignLines', () => {
  it('标出不同的行，并保留多出来的一侧', () => {
    const rows = alignLines('a\nb', 'a\nc\nd')
    expect(rows.map((row) => row.changed)).toEqual([false, true, true])
    expect(rows[2]).toEqual({ left: null, right: 'd', changed: true })
  })
})
