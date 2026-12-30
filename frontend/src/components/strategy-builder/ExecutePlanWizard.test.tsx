import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { apiClient } from '@/api/client'
import { tradingApi } from '@/api/trading'
import type { StrategyLeg } from '@/lib/strategyMath'
import { useThemeStore } from '@/stores/themeStore'
import { showToast } from '@/utils/toast'
import { ExecutePlanWizard } from './ExecutePlanWizard'

vi.mock('@/api/client', () => ({
  apiClient: {
    post: vi.fn().mockResolvedValue({ data: { data: { total_margin_required: 1000 } } }),
  },
}))
vi.mock('@/api/trading', async () => {
  const actual = await vi.importActual<typeof import('@/api/trading')>('@/api/trading')
  return { ...actual, tradingApi: { ...actual.tradingApi, placeBasketOrder: vi.fn() } }
})
vi.mock('@/utils/toast', () => ({ showToast: { error: vi.fn(), success: vi.fn() } }))

const basket = vi.mocked(tradingApi.placeBasketOrder)

function leg(o: Partial<StrategyLeg> = {}): StrategyLeg {
  return {
    id: 'a',
    segment: 'OPTION',
    side: 'BUY',
    lots: 1,
    lotSize: 25,
    expiry: '28AUG26',
    strike: 25000,
    optionType: 'CE',
    price: 10,
    marketPrice: o.price ?? 10,
    iv: 12,
    active: true,
    symbol: 'A',
    exchange: 'NFO',
    tickSize: 0.05,
    contractValid: true,
    ...o,
  }
}

async function toConfirm(legs: StrategyLeg[]) {
  render(
    <ExecutePlanWizard
      open
      onOpenChange={vi.fn()}
      legs={legs}
      exchange="NFO"
      planName="iron_condor"
      implementationSteps={[]}
      apiKey="k"
    />
  )
  fireEvent.click(screen.getByRole('button', { name: /Next/ })) // preview -> margin
  await waitFor(() => expect(screen.getByRole('button', { name: /Next/ })).toBeEnabled())
  fireEvent.click(screen.getByRole('button', { name: /Next/ })) // margin -> confirm
  fireEvent.click(screen.getByRole('checkbox'))
}

describe('ExecutePlanWizard basket path', () => {
  beforeEach(() => {
    basket.mockReset()
    vi.mocked(showToast.error).mockReset()
    vi.mocked(showToast.success).mockReset()
  })

  it('blocks execution while an open leg has no resolved contract', async () => {
    await toConfirm([leg(), leg({ id: 'b', symbol: 'B', contractValid: false })])
    expect(screen.getByRole('button', { name: 'Place basket' })).toBeDisabled()
    expect(basket).not.toHaveBeenCalled()
  })

  it('reports a rejected leg as a failure, not as success', async () => {
    basket.mockResolvedValue({
      status: 'success',
      results: [
        { symbol: 'A', status: 'success', orderid: '1' },
        { symbol: 'B', status: 'error', message: 'rejected' },
      ],
    })
    await toConfirm([leg(), leg({ id: 'b', symbol: 'B', side: 'SELL' })])
    fireEvent.click(screen.getByRole('button', { name: 'Place basket' }))
    await waitFor(() => expect(showToast.error).toHaveBeenCalled())
    expect(vi.mocked(showToast.error).mock.calls[0][0]).toMatch(/Basket partial: 1 ok, 1 rejected/)
    expect(showToast.success).not.toHaveBeenCalled()
  })

  it('an empty per-leg result list is an error', async () => {
    basket.mockResolvedValue({ status: 'success', results: [] })
    await toConfirm([leg()])
    fireEvent.click(screen.getByRole('button', { name: 'Place basket' }))
    await waitFor(() => expect(showToast.error).toHaveBeenCalled())
    expect(showToast.success).not.toHaveBeenCalled()
  })

  it('all legs ok in analyzer mode is a success that names the mode', async () => {
    basket.mockResolvedValue({
      status: 'success',
      mode: 'analyze',
      results: [{ symbol: 'A', status: 'success' }],
    })
    await toConfirm([leg()])
    fireEvent.click(screen.getByRole('button', { name: 'Place basket' }))
    await waitFor(() => expect(showToast.success).toHaveBeenCalled())
    expect(vi.mocked(showToast.success).mock.calls[0][0]).toMatch(/analyzer/)
  })
})

describe('ExecutePlanWizard unified LIMIT path (D548)', () => {
  beforeEach(() => {
    basket.mockReset()
    vi.mocked(showToast.error).mockReset()
    vi.mocked(showToast.success).mockReset()
  })

  it('sends LIMIT at the tick-snapped touch price, never MARKET', async () => {
    basket.mockResolvedValue({ status: 'success', results: [{ symbol: 'A', status: 'success' }] })
    await toConfirm([leg({ price: 10.03 })])
    fireEvent.click(screen.getByRole('button', { name: 'Place basket' }))
    await waitFor(() => expect(basket).toHaveBeenCalledTimes(1))
    const orders = basket.mock.calls[0][2]
    expect(orders).toHaveLength(1)
    expect(orders[0]).toMatchObject({
      pricetype: 'LIMIT',
      product: 'NRML',
      price: 10.05,
      quantity: 25,
    })
  })

  it('sends the current price, not the premium the plan was saved with', async () => {
    basket.mockResolvedValue({ status: 'success', results: [{ symbol: 'A', status: 'success' }] })
    await toConfirm([leg({ price: 40, marketPrice: 125.5 })])
    fireEvent.click(screen.getByRole('button', { name: 'Place basket' }))
    await waitFor(() => expect(basket).toHaveBeenCalledTimes(1))
    expect(basket.mock.calls[0][2][0]).toMatchObject({ pricetype: 'LIMIT', price: 125.5 })
  })

  it('tick-edge price: half a tick rounds up, exact tick is unchanged', async () => {
    basket.mockResolvedValue({
      status: 'success',
      results: [
        { symbol: 'A', status: 'success' },
        { symbol: 'B', status: 'success' },
      ],
    })
    await toConfirm([leg({ price: 10.025 }), leg({ id: 'b', symbol: 'B', price: 10.05 })])
    fireEvent.click(screen.getByRole('button', { name: 'Place basket' }))
    await waitFor(() => expect(basket).toHaveBeenCalled())
    expect(basket.mock.calls[0][2].map((o) => o.price)).toEqual([10.05, 10.05])
  })

  it('missing touch price refuses: no order, no MARKET fallback', async () => {
    await toConfirm([leg(), leg({ id: 'b', symbol: 'B', price: 0 })])
    expect(screen.getByRole('button', { name: 'Place basket' })).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: 'Place basket' }))
    expect(basket).not.toHaveBeenCalled()
  })

  it('no executable legs (all inactive) places nothing', async () => {
    await toConfirm([leg({ active: false })])
    expect(screen.getByRole('button', { name: 'Place basket' })).toBeDisabled()
    expect(basket).not.toHaveBeenCalled()
  })

  it('unchecked confirmation places nothing', async () => {
    await toConfirm([leg()])
    fireEvent.click(screen.getByRole('checkbox'))
    expect(screen.getByRole('button', { name: 'Place basket' })).toBeDisabled()
    expect(basket).not.toHaveBeenCalled()
  })

  it('partial fill shows an explicit unfilled-leg warning in the result', async () => {
    basket.mockResolvedValue({
      status: 'success',
      results: [
        { symbol: 'A', status: 'success', orderid: '1' },
        { symbol: 'B', status: 'error', message: 'rejected' },
      ],
    })
    await toConfirm([leg(), leg({ id: 'b', symbol: 'B', side: 'SELL' })])
    fireEvent.click(screen.getByRole('button', { name: 'Place basket' }))
    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toMatch(/Partial basket: B not placed/)
    expect(alert.textContent).toMatch(/naked leg/)
  })

  it('a failed broker response stays on confirm with no result view', async () => {
    basket.mockResolvedValue({ status: 'error', message: 'no' })
    await toConfirm([leg()])
    fireEvent.click(screen.getByRole('button', { name: 'Place basket' }))
    await waitFor(() => expect(showToast.error).toHaveBeenCalledWith('no'))
    expect(screen.queryByRole('alert')).toBeNull()
    expect(screen.getByRole('button', { name: 'Place basket' })).toBeEnabled()
  })
})

describe('ExecutePlanWizard confirm text names the mode', () => {
  it('promises no real orders in Analyze mode, and a mode change unticks the box', async () => {
    useThemeStore.setState({ appMode: 'analyzer' })
    await toConfirm([leg()])
    expect(screen.getByText(/Analyze mode: no real orders/)).toBeInTheDocument()
    expect(screen.queryByText(/places real orders/)).toBeNull()
    act(() => useThemeStore.setState({ appMode: 'live' }))
    expect(screen.getByRole('checkbox')).not.toBeChecked()
    expect(screen.getByRole('button', { name: 'Place basket' })).toBeDisabled()
    expect(screen.getByText(/places real orders/)).toBeInTheDocument()
  })
})

describe('ExecutePlanWizard reopened', () => {
  it('starts over at the preview with the box unticked', async () => {
    const wizard = (open: boolean) => (
      <ExecutePlanWizard
        open={open}
        onOpenChange={vi.fn()}
        legs={[leg()]}
        exchange="NFO"
        planName="iron_condor"
        implementationSteps={[]}
        apiKey="k"
      />
    )
    const view = render(wizard(true))
    fireEvent.click(screen.getByRole('button', { name: /Next/ }))
    await waitFor(() => expect(screen.getByRole('button', { name: /Next/ })).toBeEnabled())
    fireEvent.click(screen.getByRole('button', { name: /Next/ }))
    fireEvent.click(screen.getByRole('checkbox'))
    view.rerender(wizard(false))
    view.rerender(wizard(true))
    expect(screen.queryByRole('checkbox')).toBeNull()
    expect(screen.getByRole('button', { name: /Next/ })).toBeInTheDocument()
  })
})

describe('ExecutePlanWizard margin step', () => {
  async function toMargin(data: Record<string, unknown>) {
    vi.mocked(apiClient.post).mockResolvedValue({ data: { data } })
    render(
      <ExecutePlanWizard
        open
        onOpenChange={vi.fn()}
        legs={[leg()]}
        exchange="NFO"
        planName="long_call"
        implementationSteps={[]}
        apiKey="k"
      />
    )
    fireEvent.click(screen.getByRole('button', { name: /Next/ }))
    await waitFor(() => expect(screen.getByRole('button', { name: /Next/ })).toBeEnabled())
  }

  it('never shows a zero margin for a new basket', async () => {
    await toMargin({ total_margin_required: 0 })
    expect(screen.getByText(/Unavailable/)).toBeInTheDocument()
    expect(screen.queryByText('₹0')).not.toBeInTheDocument()
  })

  it('says when the figure is the paper simulator estimate', async () => {
    await toMargin({ total_margin_required: 1000, estimate: true })
    expect(screen.getByText('Margin (paper simulator estimate)')).toBeInTheDocument()
    expect(screen.getByText('₹1,000')).toBeInTheDocument()
  })
})
