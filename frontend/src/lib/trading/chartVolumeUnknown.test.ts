import { createChart } from 'openalgo-charts'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { volumeUnderElements } from './chartTypes'

// D410: unknown volume is not 0, and a sum with an unknown bar is not a total.
const bar = (time: number, volume?: number | null) =>
  ({ time, open: 1, high: 2, low: 0.5, close: 1.5, volume }) as never

afterEach(() => vi.restoreAllMocks())

describe('volume under a transformed element', () => {
  const elements = [bar(120), bar(240), bar(300)]
  const sums = (...volumes: (number | null | undefined)[]) =>
    volumeUnderElements(
      elements,
      volumes.map((v, i) => bar(60 * (i + 1), v))
    ).map((b) => b.close)

  it('is unknown when any bar under it is unknown, and only for that element', () => {
    expect(sums(10, null, 30, 40, 50)).toEqual([NaN, 70, 50])
    expect(sums(10, 20, undefined, 40, 50)).toEqual([30, NaN, 50])
  })

  it('keeps a true zero and an element with no bar under it', () => {
    expect(sums(0, 0, 30, 40)).toEqual([0, 70, 0])
  })

  it('is unknown when a bar still forming after the last element is unknown', () => {
    expect(sums(1, 2, 3, 4, 5, null)).toEqual([3, 7, NaN])
  })

  it('draws an unknown bar as a gap without upsetting the histogram', () => {
    vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(
      new Proxy(
        { measureText: () => ({ width: 7 }) },
        { get: (t, k) => t[k as keyof typeof t] ?? (() => {}) }
      ) as unknown as CanvasRenderingContext2D
    )
    const chart = createChart(document.createElement('div'), {
      raf: {
        schedule: (cb) => {
          cb()
          return 1
        },
        cancel() {},
      },
    })
    chart.applySize(800, 600)
    const series = chart.addSeries('histogram')
    series.setData(
      [10, NaN, 30].map((v, i) => ({ time: 60 * (i + 1), open: 0, high: v, low: 0, close: v }))
    )
    chart.fitContent()
    expect(series.getData().map((b) => b.close)).toEqual([10, NaN, 30])
    const y = chart.priceToCoordinate(30)
    expect(Number.isFinite(y)).toBe(true)
    chart.destroy()
  })
})
