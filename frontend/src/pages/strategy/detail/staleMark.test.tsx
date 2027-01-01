// D752: a stale replay price is marked on the strategy tabs and the sandbox P&L page, whose
// prices come from rows that carry no flag of their own.
import { render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import type { StrategyLiveState } from '@/api/strategy_module'
import { PositionsView } from '@/components/sandbox/PnLViews'
import type { Strategy } from '@/types/strategy_module'
import { LiveTab } from './LiveTab'
import { PositionsTab } from './PositionsTab'

const SYMBOL = 'NIFTY28MAY2625000CE'

vi.mock('@/hooks/useMarketData', () => ({
  useMarketData: () => ({
    data: new Map([
      [`NFO:${SYMBOL}`, { data: { ltp: 5, stale: true, simulated: true }, lastUpdate: Date.now() }],
    ]),
    isConnected: true,
    isPaused: false,
    isFallbackMode: false,
  }),
}))

vi.mock('@/api/strategy_module', async () => {
  const actual =
    await vi.importActual<typeof import('@/api/strategy_module')>('@/api/strategy_module')
  return {
    ...actual,
    useBrokerBook: () => ({
      rows: [
        {
          symbol: SYMBOL,
          exchange: 'NFO',
          product: 'NRML',
          quantity: 25,
          average_price: 10,
          ltp: 5,
          pnl: -125,
        },
      ],
      unavailable: false,
    }),
  }
})

const strategy = {
  id: 7,
  status: 'running',
  current_run_id: 42,
  product: 'NRML',
  legs: [{ id: 1, segment: 'options', position: 'B', lots: 1 }],
} as unknown as Strategy

const live = {
  status: 'ws',
  runId: 42,
  checkpoint: null,
  legs: [{ leg_id: 1, symbol: SYMBOL, exchange: 'NFO', ltp: 5, status: 'open', mtm: 0 }],
} as unknown as StrategyLiveState

const mark = () => screen.getByText('old price')

describe('stale mark (D752)', () => {
  it('marks the positions tab LTP', () => {
    render(
      <PositionsTab strategy={strategy} orders={[]} live={live} runs={[]} loading={false} active />
    )
    expect(mark()).toBeInTheDocument()
  })

  it('marks the live tab leg LTP', () => {
    render(
      <LiveTab
        strategy={strategy}
        orders={[]}
        live={live}
        lastRun={null}
        closingLegIds={new Set()}
        onCloseLeg={() => {}}
      />
    )
    expect(mark()).toBeInTheDocument()
  })

  it('marks the sandbox P&L position LTP', () => {
    render(
      <PositionsView
        rows={[
          {
            symbol: SYMBOL,
            exchange: 'NFO',
            product: 'NRML',
            quantity: 25,
            average_price: 10,
            ltp: 5,
            status: 'Open',
          } as never,
        ]}
        money={(v) => String(v)}
        phone={false}
      />
    )
    expect(mark()).toBeInTheDocument()
  })
})
