import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { describe, expect, it, vi } from 'vitest'
import type { PortfolioEntry } from '@/api/strategy-portfolio'
import StrategyPortfolio from './StrategyPortfolio'

const mocks = vi.hoisted(() => ({ list: vi.fn() }))

vi.mock('@/api/strategy-portfolio', () => ({
  strategyPortfolioApi: { list: mocks.list, remove: vi.fn() },
}))
vi.mock('@/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/client')>()),
  apiClient: { post: vi.fn(async () => ({ data: { status: 'success', results: [] } })) },
}))
vi.mock('@/stores/authStore', () => ({
  useAuthStore: () => ({ apiKey: 'test-api-key', user: { broker: null } }),
}))
vi.mock('@/hooks/useMarketData', () => ({
  useMarketData: () => ({ data: new Map(), isConnected: false }),
}))

const leg = {
  id: 'closed',
  segment: 'OPTION' as const,
  side: 'BUY' as const,
  lots: 1,
  lotSize: 65,
  expiry: '29DEC26',
  strike: 24_000,
  optionType: 'CE' as const,
  price: 100,
  iv: 12,
  active: true,
  symbol: 'NIFTY29DEC2624000CE',
}

const entry: PortfolioEntry = {
  id: 1,
  watchlist: 'mytrades',
  name: 'Half closed spread',
  exchange: 'NFO',
  underlying: 'NIFTY',
  expiry: '29DEC26',
  notes: null,
  created_at: null,
  updated_at: null,
  legs: [
    { ...leg, exitPrice: 130 },
    { ...leg, id: 'open', side: 'SELL', strike: 24_200, symbol: 'NIFTY29DEC2624200CE' },
  ],
}

describe('StrategyPortfolio with an open leg that has no quote', () => {
  it('says the total leaves it out instead of counting it as zero', async () => {
    mocks.list.mockImplementation(async (watchlist: string) => ({
      items: watchlist === 'mytrades' ? [entry] : [],
    }))

    render(
      <MemoryRouter>
        <StrategyPortfolio />
      </MemoryRouter>
    )

    // The closed leg realised (130 - 100) x 65.
    expect(await screen.findByText('1 unpriced')).toBeVisible()
    expect(screen.getByText(/Without 1 open leg that has no price/)).toBeVisible()
    expect(screen.getAllByText(/\+₹1,950/).length).toBeGreaterThan(0)
  })
})
