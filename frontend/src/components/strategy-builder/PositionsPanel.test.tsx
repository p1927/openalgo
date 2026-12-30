import { render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { makeFormatCurrency } from '@/lib/utils'
import { PositionsPanel } from './PositionsPanel'

function renderPanel(
  probOfProfit: number | null,
  overrides: Partial<React.ComponentProps<typeof PositionsPanel>> = {}
) {
  const noop = vi.fn()
  render(
    <PositionsPanel
      legs={[]}
      onToggleLeg={noop}
      onToggleSide={noop}
      onEditLeg={noop}
      onRemoveLeg={noop}
      onToggleAll={noop}
      onReset={noop}
      probOfProfit={probOfProfit}
      maxProfit={0}
      maxLoss={0}
      breakevens={[]}
      totalPnl={0}
      netCredit={0}
      estPremium={0}
      formatCurrency={makeFormatCurrency(null)}
      {...overrides}
    />
  )
}

describe('PositionsPanel probability of profit', () => {
  it('renders a finite zero probability as 0.00%', () => {
    renderPanel(0)

    expect(screen.getByText('0.00%')).toBeVisible()
  })

  it('renders unavailable probability as a dash', () => {
    renderPanel(null)

    // A missing value prints as '--'.
    expect(screen.getByText('Prob. of Profit').nextElementSibling).toHaveTextContent('--')
  })

  it('uses the injected Delta Exchange formatter for currency-denominated metrics', () => {
    renderPanel(0.5, {
      maxProfit: 1_234.5,
      formatCurrency: makeFormatCurrency('deltaexchange'),
    })

    expect(screen.getByText('$1,234.50')).toBeVisible()
    expect(screen.getByText('Max Profit').nextElementSibling).not.toHaveTextContent('₹')
  })
})

describe('PositionsPanel hub plan bounds', () => {
  it('names an unlimited side instead of printing a number for it', () => {
    renderPanel(null, {
      legs: [
        {
          id: 'l1',
          segment: 'OPTION',
          side: 'SELL',
          lots: 1,
          lotSize: 65,
          expiry: '03NOV26',
          strike: 22600,
          optionType: 'CE',
          price: 282,
          iv: 0,
          active: true,
          symbol: 'NIFTY03NOV2622600CE',
        },
      ],
      planNetPnl: { gross_max_profit: 18330, gross_max_loss: -Infinity },
    })

    expect(screen.getByText('Gross max loss: Unlimited')).toBeInTheDocument()
  })
})

describe('PositionsPanel says what it cannot work out', () => {
  const leg = {
    id: 'l1',
    segment: 'OPTION' as const,
    side: 'SELL' as const,
    lots: 1,
    lotSize: 65,
    expiry: '03NOV26',
    strike: 22600,
    optionType: 'CE' as const,
    price: 80,
    iv: 12,
    active: true,
    symbol: 'NIFTY03NOV2622600CE',
  }

  it('names a held leg with no entry price', () => {
    renderPanel(null, { legs: [{ ...leg, price: 0 }], totalPnl: Number.NaN })

    expect(screen.getByText(/No entry price for 1 leg,/)).toBeVisible()
    expect(screen.getByText('Total P&L').nextElementSibling).toHaveTextContent('--')
  })

  it('names an expired leg that was never closed', () => {
    // 3 Nov 2026 15:31 IST.
    renderPanel(null, { legs: [leg], now: new Date('2026-11-03T10:01:00Z') })

    expect(screen.getByText(/1 leg has expired and is not closed/)).toBeVisible()
  })

  it('says nothing of a leg closed before it expired', () => {
    renderPanel(null, {
      legs: [{ ...leg, exitPrice: 0 }],
      now: new Date('2026-11-04T10:00:00Z'),
    })

    expect(screen.queryByText(/expired/)).toBeNull()
  })
})
