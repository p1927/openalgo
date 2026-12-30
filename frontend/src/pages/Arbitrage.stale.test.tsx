// D671/D752: an old replay price is never prefilled into a spread order.
import { act, fireEvent, render, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import Arbitrage from './Arbitrage'

const feed = vi.hoisted(() => ({ callbacks: new Map<string, (d: unknown) => void>() }))

vi.mock('@/lib/MarketDataManager', () => ({
  MarketDataManager: {
    getInstance: () => ({
      setAutoReconnect: () => {},
      connect: () => {},
      addStateListener: () => () => {},
      getCachedData: () => undefined,
      subscribe: (symbol: string, _e: string, _m: string, cb: (d: unknown) => void) => {
        feed.callbacks.set(symbol, cb)
        return () => {}
      },
    }),
  },
}))
vi.mock('@/contexts/MarketDataContext', () => ({ useMarketDataContextOptional: () => null }))
vi.mock('@/api/arbitrage', () => ({
  arbitrageApi: {
    getUniverse: async () => ({
      status: 'success',
      data: {
        generated_at: '',
        symbols: [
          { symbol: 'NEARFUT', exchange: 'NFO' },
          { symbol: 'FARFUT', exchange: 'NFO' },
        ],
        pairs: [
          {
            id: 'p',
            underlying: 'NIFTY',
            exchange: 'NFO',
            type: 'near-next',
            near: { symbol: 'NEARFUT', exchange: 'NFO', expiry: 'A', lotsize: 25, tick_size: 0.05 },
            far: { symbol: 'FARFUT', exchange: 'NFO', expiry: 'B', lotsize: 25, tick_size: 0.05 },
          },
        ],
      },
    }),
  },
}))

const tick = (symbol: string, data: object) =>
  feed.callbacks.get(symbol)?.({ data, lastUpdate: Date.now() })

beforeEach(() => {
  vi.useFakeTimers()
})

describe('Arbitrage with a stale leg', () => {
  it('leaves the stale leg price empty', async () => {
    render(<Arbitrage />)
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0)
    })
    act(() => {
      tick('NEARFUT', { ltp: 100, bid_price: 99, ask_price: 101 })
      tick('FARFUT', { ltp: 110, bid_price: 109, ask_price: 111 })
      vi.advanceTimersByTime(800)
    })
    // The near leg goes stale before the table recomputes: the row's Trade is still enabled.
    tick('NEARFUT', { ltp: 77, stale: true, bid_price: 0, ask_price: 0 })
    fireEvent.click(screen.getAllByRole('button', { name: 'Trade' })[0])

    expect(screen.getByPlaceholderText('Near leg limit price')).toHaveValue(null)
    expect(screen.getByPlaceholderText('Far leg limit price')).not.toHaveValue(null)
  })
})
