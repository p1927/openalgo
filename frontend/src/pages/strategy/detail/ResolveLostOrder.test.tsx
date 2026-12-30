import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { resolveLostOrder } from '@/api/strategy_module'
import type { Order } from '@/types/strategy_module'
import { ResolveLostOrder } from './ResolveLostOrder'

vi.mock('@/api/strategy_module', () => ({
  resolveLostOrder: vi.fn(),
  strategyQueryKeys: { strategy: () => ['s'], orders: () => ['o'] },
}))

const order = {
  id: 5,
  action: 'BUY',
  qty: 75,
  symbol: 'NIFTY28MAY2624000CE',
  status: 'open',
  broker_order_id: 'BRK-9',
} as unknown as Order

const show = (value: Order) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ResolveLostOrder strategyId={1} order={value} />
    </QueryClientProvider>
  )

describe('ResolveLostOrder for a working order with a broker id', () => {
  beforeEach(() => vi.mocked(resolveLostOrder).mockReset().mockResolvedValue('cancelled'))

  it('says what to check and sends the filled quantity the owner states', async () => {
    const user = userEvent.setup()
    show(order)
    await user.click(screen.getByRole('button', { name: 'Resolve' }))
    expect(screen.getByText(/In the broker's app, check/)).toBeInTheDocument()
    const settle = screen.getByRole('button', { name: 'Settle as cancelled' })
    expect(settle).toBeDisabled()

    const filled = screen.getByLabelText('Filled quantity (0 to 75)')
    await user.type(filled, '76')
    expect(settle).toBeDisabled()
    await user.clear(filled)
    await user.type(filled, '0')
    await user.click(screen.getByLabelText('I also hold this contract outside my strategies'))
    await user.click(settle)

    expect(resolveLostOrder).toHaveBeenCalledWith(
      1,
      5,
      expect.objectContaining({
        outcome: 'cancelled',
        filled_qty: 0,
        confirm_extra_position: true,
      })
    )
  })

  it('offers nothing for a finished order', () => {
    show({ ...order, status: 'cancelled' })
    expect(screen.queryByRole('button', { name: 'Resolve' })).not.toBeInTheDocument()
  })
})
