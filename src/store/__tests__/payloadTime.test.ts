import { describe, it, expect, vi, afterEach } from 'vitest'
import { payloadTime } from '../useMarketStore'

describe('payloadTime', () => {
  afterEach(() => vi.useRealTimers())

  it('converts the backend epoch-seconds timestamp to ms', () => {
    expect(payloadTime(1_764_557_000)).toBe(1_764_557_000_000)
  })

  it('keeps a ms timestamp (mock fallback) as is', () => {
    expect(payloadTime(1_764_557_000_123)).toBe(1_764_557_000_123)
  })

  it('falls back to now when the payload has no usable timestamp', () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-11-30T12:00:00Z'))
    const now = Date.now()
    for (const ts of [undefined, null, 0, -5, Number.NaN]) {
      expect(payloadTime(ts as number | null | undefined)).toBe(now)
    }
  })
})
