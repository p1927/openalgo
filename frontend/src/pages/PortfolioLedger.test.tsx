import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { portfolioLedgerApi } from '@/api/portfolio-ledger'
import PortfolioLedger from './PortfolioLedger'

// Journey J-UOA-004: an unavailable figure shows as a dash, never as Rs 0 safe to withdraw.

vi.mock('@/api/portfolio-ledger', () => ({
  portfolioLedgerApi: { getRollup: vi.fn(), getPerformance: vi.fn() },
}))

const api = vi.mocked(portfolioLedgerApi)

const ROLLUP = {
  status: 'success' as const,
  capital_at_risk: 5000,
  banked_pnl: 1200,
  open_strategies: [],
  unprofiled_open_strategies: ['straddle-1'],
}

function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })
  render(
    <QueryClientProvider client={client}>
      <PortfolioLedger />
    </QueryClientProvider>
  )
}

async function safeToWithdraw() {
  const title = await screen.findByText('Safe to Withdraw')
  const card = title.closest('[data-slot="card"]') ?? title.parentElement?.parentElement
  return card?.querySelector('span.text-2xl') as HTMLElement
}

beforeEach(() => {
  api.getRollup.mockResolvedValue({ ...ROLLUP, safe_to_withdraw: null })
  api.getPerformance.mockRejectedValue(new Error('performance is down'))
})

describe('Portfolio Ledger', () => {
  it.each([null, undefined])('shows a %s safe-to-withdraw as a plain dash', async (value) => {
    api.getRollup.mockResolvedValue({ ...ROLLUP, safe_to_withdraw: value })
    mount()
    const figure = await safeToWithdraw()
    expect(figure.textContent).toBe('—')
    expect(figure.className).not.toMatch(/destructive|emerald/)
  })

  it('keeps the warning emphasis on a negative figure', async () => {
    api.getRollup.mockResolvedValue({ ...ROLLUP, safe_to_withdraw: -3800 })
    mount()
    const figure = await safeToWithdraw()
    expect(figure.textContent).toContain('3,800')
    expect(figure.className).toMatch(/destructive/)
  })

  it('alerts when performance cannot be read, and names strategies left out of the risk', async () => {
    mount()
    expect(await screen.findByText('Failed to load performance')).toBeInTheDocument()
    expect(screen.getByText(/excluded from "Capital at Risk"/)).toHaveTextContent('straddle-1')
  })
})
