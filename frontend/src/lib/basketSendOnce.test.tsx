import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { tradingApi } from '@/api/trading'
import { ExecutePlanWizard } from '@/components/strategy-builder/ExecutePlanWizard'
import { ExecuteBasketDialog } from '@/components/trading/ExecuteBasketDialog'
import type { StrategyLeg } from '@/lib/strategyMath'
import { showToast } from '@/utils/toast'

vi.mock('@/api/client', () => ({
  apiClient: {
    post: vi.fn().mockResolvedValue({ data: { data: { total_margin_required: 1000 } } }),
  },
}))
vi.mock('@/api/trading', async () => {
  const actual = await vi.importActual<typeof import('@/api/trading')>('@/api/trading')
  return {
    ...actual,
    tradingApi: {
      ...actual.tradingApi,
      placeBasketOrder: vi.fn(),
      placeOrder: vi.fn(),
      getFunds: vi.fn().mockResolvedValue({ data: { availablecash: 100000 } }),
    },
  }
})
vi.mock('@/utils/toast', () => ({ showToast: { error: vi.fn(), success: vi.fn() } }))

const basket = vi.mocked(tradingApi.placeBasketOrder)
const single = vi.mocked(tradingApi.placeOrder)

const leg: StrategyLeg = {
  id: 'a',
  segment: 'OPTION',
  side: 'BUY',
  lots: 1,
  lotSize: 25,
  expiry: '28AUG26',
  strike: 25000,
  optionType: 'CE',
  price: 10,
  iv: 12,
  active: true,
  symbol: 'A',
  exchange: 'NFO',
  tickSize: 0.05,
  contractValid: true,
}

const ok = { status: 'success' as const, results: [{ symbol: 'A', status: 'success' as const }] }
const queued = {
  status: 'success' as const,
  mode: 'semi_auto',
  message: 'Order queued for approval in Action Center',
}

async function next() {
  await waitFor(() => expect(screen.getByRole('button', { name: /Next/ })).toBeEnabled())
  fireEvent.click(screen.getByRole('button', { name: /Next/ }))
}

async function wizardToConfirm(planKind: 'options' | 'stock' = 'options') {
  render(
    <ExecutePlanWizard
      open
      onOpenChange={vi.fn()}
      legs={planKind === 'options' ? [leg] : []}
      exchange="NFO"
      planName="plan"
      implementationSteps={[]}
      planKind={planKind}
      stockOrder={{ symbol: 'INFY', exchange: 'NSE', action: 'BUY', quantity: 1 }}
      apiKey="k"
    />
  )
  await next()
  await next()
  fireEvent.click(screen.getByRole('checkbox'))
}

const dialog = () =>
  render(
    <ExecuteBasketDialog
      open
      onOpenChange={vi.fn()}
      legs={[leg]}
      exchange="NFO"
      strategyName="s"
      apiKey="k"
    />
  )

const place = () => screen.queryByRole('button', { name: /^(Place basket|Place order|Execute)/ })

/** Click whatever place button is on screen, going Back to it first when the wizard allows. */
function tryAgain() {
  const back = screen.queryByRole('button', { name: /Back/ })
  if (back && !place()) fireEvent.click(back)
  const button = place()
  if (button) fireEvent.click(button)
}

describe('a basket is sent once', () => {
  beforeEach(() => {
    basket.mockReset()
    single.mockReset()
    vi.mocked(showToast.error).mockReset()
    vi.mocked(showToast.success).mockReset()
  })

  it('the wizard does not resend after Back from the result step', async () => {
    basket.mockResolvedValue(ok)
    await wizardToConfirm()
    fireEvent.click(screen.getByRole('button', { name: 'Place basket' }))
    await screen.findByRole('button', { name: 'Done' })
    tryAgain()
    expect(basket).toHaveBeenCalledTimes(1)
  })

  it.each([
    ['a lost reply', new Error('Network Error')],
    ['a 500', Object.assign(new Error('HTTP 500'), { response: { status: 500 } })],
  ])('%s may have placed it: no resend, and it says to check the order book', async (_n, err) => {
    basket.mockRejectedValue(err)
    dialog()
    fireEvent.click(screen.getByRole('button', { name: /Execute \(1\)/ }))
    expect(await screen.findByRole('alert')).toHaveTextContent(/check the order book/i)
    tryAgain()
    expect(basket).toHaveBeenCalledTimes(1)
  })

  it('a definite refusal (400) may be sent again', async () => {
    basket.mockRejectedValue(Object.assign(new Error('bad'), { response: { status: 400 } }))
    dialog()
    fireEvent.click(screen.getByRole('button', { name: /Execute \(1\)/ }))
    await waitFor(() => expect(showToast.error).toHaveBeenCalled())
    await waitFor(() => expect(screen.getByRole('button', { name: /Execute \(1\)/ })).toBeEnabled())
    tryAgain()
    await waitFor(() => expect(basket).toHaveBeenCalledTimes(2))
  })

  it('a semi-auto queued basket is queued, not a partial or naked leg, and is not resent', async () => {
    basket.mockResolvedValue(queued)
    await wizardToConfirm()
    fireEvent.click(screen.getByRole('button', { name: 'Place basket' }))
    expect(await screen.findByRole('alert')).toHaveTextContent(/queued for approval/i)
    expect(screen.queryByText(/naked leg|Partial basket/i)).toBeNull()
    tryAgain()
    expect(basket).toHaveBeenCalledTimes(1)
  })

  it('a queued stock order is not reported as placed', async () => {
    single.mockResolvedValue(queued as never)
    await wizardToConfirm('stock')
    fireEvent.click(screen.getByRole('button', { name: 'Place order' }))
    expect(await screen.findByRole('alert')).toHaveTextContent(/queued for approval/i)
    expect(showToast.success).not.toHaveBeenCalled()
    tryAgain()
    expect(single).toHaveBeenCalledTimes(1)
  })
})
