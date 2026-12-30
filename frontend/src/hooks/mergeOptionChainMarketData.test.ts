import { describe, expect, it } from 'vitest'
import { MarketDataManager, type SymbolData } from '@/lib/MarketDataManager'
import type { OptionChainResponse } from '@/types/option-chain'
import { mergeOptionChainMarketData } from './useOptionChainLive'

function option(symbol: string, ltp: number) {
  return {
    symbol,
    label: symbol,
    ltp,
    bid: ltp - 1,
    ask: ltp + 1,
    bid_qty: 10,
    ask_qty: 10,
    open: ltp,
    high: ltp + 5,
    low: ltp - 5,
    prev_close: ltp - 2,
    volume: 100,
    oi: 200,
    lotsize: 65,
    tick_size: 5,
    implied_volatility: 15,
  }
}

function polledChain(): OptionChainResponse {
  return {
    status: 'success',
    underlying: 'NIFTY',
    underlying_symbol: 'NIFTY',
    underlying_exchange: 'NSE_INDEX',
    underlying_ltp: 24234,
    underlying_prev_close: 24232,
    expiry_date: '25AUG26',
    expiry_ts: 1787652000,
    server_ts: 1787304582,
    atm_strike: 24250,
    forward_price: 24286.7,
    chain: [
      {
        strike: 24250,
        ce: option('NIFTY25AUG2624250CE', 99.85),
        pe: option('NIFTY25AUG2624250PE', 63.4),
      },
    ],
  }
}

describe('mergeOptionChainMarketData', () => {
  it('keeps the polled price when a WebSocket tick reports ltp/bid/ask as 0', () => {
    // A depth-only or partial tick can legitimately carry ltp: 0 (the field
    // simply wasn't part of that message) rather than omitting it. That must
    // not overwrite a perfectly good polled price with a literal 0 -- doing
    // so zeroes every downstream Greek/IV computation for the leg (the
    // "Find the Cheese" all-dashes bug).
    const marketData = new Map<string, SymbolData>([
      [
        'NFO:NIFTY25AUG2624250CE',
        {
          symbol: 'NIFTY25AUG2624250CE',
          exchange: 'NFO',
          data: { ltp: 0, bid_price: 0, ask_price: 0 },
        },
      ],
    ])

    const merged = mergeOptionChainMarketData(polledChain(), 'NFO', marketData, 0)
    const ce = merged.chain[0].ce
    expect(ce?.ltp).toBe(99.85)
    expect(ce?.bid).toBe(98.85)
    expect(ce?.ask).toBe(100.85)
  })

  it('still applies a genuine nonzero tick price', () => {
    const marketData = new Map<string, SymbolData>([
      [
        'NFO:NIFTY25AUG2624250CE',
        {
          symbol: 'NIFTY25AUG2624250CE',
          exchange: 'NFO',
          data: { ltp: 105, bid_price: 100, ask_price: 110 },
        },
      ],
    ])

    const merged = mergeOptionChainMarketData(polledChain(), 'NFO', marketData, 0)
    const ce = merged.chain[0].ce
    expect(ce?.ltp).toBe(105)
    expect(ce?.bid).toBe(100)
    expect(ce?.ask).toBe(110)
  })
})

describe('stale flag of a socket tick (replay)', () => {
  const symbol = 'NIFTY25AUG2624250CE'

  // The shape the simulator adapter publishes for a strike that did not trade on the replay day.
  const untraded = {
    ltp: 40,
    stale: true,
    simulated: true,
    bid: 39.95,
    ask: 40.05,
    bid_price: 39.95,
    ask_price: 40.05,
    bid_size: 100,
    ask_size: 100,
    depth: { buy: [{ price: 39.95, quantity: 100 }], sell: [{ price: 40.05, quantity: 100 }] },
  }

  function chainAfter(...ticks: object[]) {
    MarketDataManager.resetInstance()
    const manager = MarketDataManager.getInstance()
    let latest: SymbolData | undefined
    manager.subscribe(symbol, 'NFO', 'Depth', (update) => {
      latest = update
    })
    for (const data of ticks) {
      const message = { type: 'market_data', symbol, exchange: 'NFO', data }
      ;(manager as unknown as { handleMessage: (e: MessageEvent) => void }).handleMessage(
        new MessageEvent('message', { data: JSON.stringify(message) })
      )
    }
    const cache = new Map([[`NFO:${symbol}`, latest as SymbolData]])
    MarketDataManager.resetInstance()
    return mergeOptionChainMarketData(polledChain(), 'NFO', cache, 0).chain[0].ce
  }

  it('marks the leg and gives it no book or Greeks, as the REST chain does', () => {
    const ce = chainAfter(untraded)
    expect(ce).toMatchObject({ ltp: 40, stale: true, bid: 0, ask: 0, bid_qty: 0, ask_qty: 0 })
    expect(ce?.delta).toBeUndefined()
  })

  it('clears the mark when the strike trades', () => {
    const { stale: _, ...traded } = untraded
    const ce = chainAfter(untraded, { ...traded, ltp: 45 })
    expect(ce?.ltp).toBe(45)
    expect(ce?.stale).toBeFalsy()
    expect(ce?.bid).toBeGreaterThan(0)
  })
})
