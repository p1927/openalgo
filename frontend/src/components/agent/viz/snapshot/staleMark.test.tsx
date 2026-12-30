// D752: a read that came back with an old replay price says so on its card.
import { render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { DepthCard } from './DepthCard'
import { QuoteCard } from './QuoteCard'

vi.mock('@/lib/MarketDataManager', () => import('@/test/marketDataHarness'))

const card = (read: string, data: Record<string, unknown>) =>
  ({
    read,
    args: { symbol: 'X', exchange: 'NFO' },
    data: { symbol: 'X', exchange: 'NFO', ...data },
    as_of: 0,
    mode: 'live',
    nearMonths: [],
  }) as never

describe('stale mark on snapshot cards', () => {
  it('marks a stale quote', () => {
    render(<QuoteCard snapshot={card('quotes', { quote: { ltp: 5, stale: true } })} />)
    expect(screen.getByText('old price')).toBeInTheDocument()
  })

  it('marks a stale depth read', () => {
    render(<DepthCard snapshot={card('depth', { depth: { ltp: 5, stale: true } })} />)
    expect(screen.getByText('old price')).toBeInTheDocument()
  })
})
