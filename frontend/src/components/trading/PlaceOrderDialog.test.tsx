/**
 * The order ticket the chart opens while One-Click is off. What is pinned:
 * the Lots box reads the lots the ticket carries (a 150-unit ticket on a
 * 75-lot contract is 2, not 1, and it places 150 either way); a caller's own
 * route takes the confirmed order instead of the bare API post; and the
 * dialog can be portalled into the caller, for a fullscreen pane.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { tradingApi } from '@/api/trading'
import { useBrokerStore } from '@/stores/brokerStore'
import { render, screen, userEvent, waitFor } from '@/test/test-utils'
import { showToast } from '@/utils/toast'
import { lotsFor, PlaceOrderDialog } from './PlaceOrderDialog'

vi.mock('@/api/trading', async () => {
  const actual = await vi.importActual<typeof import('@/api/trading')>('@/api/trading')
  return {
    ...actual,
    tradingApi: { ...actual.tradingApi, placeOrder: vi.fn(), placeGttOrder: vi.fn() },
  }
})

vi.mock('@/utils/toast', () => ({
  showToast: { error: vi.fn(), success: vi.fn(), refusal: vi.fn(), gttPlaced: vi.fn() },
}))

// The key the auth store holds. Null is the state an in-app broker login left
// it in before it re-read the session (issue 2417).
let storedApiKey: string | null = 'test-api-key'

vi.mock('@/stores/authStore', () => ({
  useAuthStore: () => ({ apiKey: storedApiKey }),
}))

let quoteError: string | null = null

let replayPass: string | undefined

vi.mock('@/hooks/useSimulatorStatus', () => ({
  useSimulatorStatus: () => ({ status: replayPass ? { replay_pass: replayPass } : null }),
}))

vi.mock('@/hooks/useLiveQuote', () => ({
  useLiveQuote: () => ({
    data: {
      ltp: 100,
      close: 99,
      change: 1,
      changePercent: 1.01,
      bidPrice: 99.95,
      askPrice: 100.05,
      bidSize: 10,
      askSize: 10,
      depth: undefined,
    },
    isLive: false,
    isConnected: false,
    isLoading: false,
    isPaused: false,
    isFallbackMode: false,
    dataSource: 'none',
    refresh: async () => {},
    error: quoteError,
  }),
}))

const placeOrder = vi.mocked(tradingApi.placeOrder)

const nifty = {
  open: true,
  onOpenChange: () => {},
  symbol: 'NIFTY28MAR2420800CE',
  exchange: 'NFO',
  action: 'BUY' as const,
  quantity: 150,
  lotSize: 75,
  tickSize: 0.05,
  product: 'NRML' as const,
  priceType: 'MARKET' as const,
  strategy: 'chart-trading',
}

describe('lotsFor', () => {
  it('reads the lot count out of a quantity in units', () => {
    expect(lotsFor(150, 75)).toBe(2)
    expect(lotsFor(75, 75)).toBe(1)
    expect(lotsFor(1, 1)).toBe(1)
  })

  it('is one lot when nothing was supplied, as the option chain relies on', () => {
    expect(lotsFor(undefined, 75)).toBe(1)
    expect(lotsFor(150, 0)).toBe(1)
  })
})

describe('PlaceOrderDialog', () => {
  beforeEach(() => {
    placeOrder.mockReset()
    storedApiKey = 'test-api-key'
    quoteError = null
  })

  it('says why a contract has no price', () => {
    quoteError = 'No replay bar for NIFTY28MAR2420800CE/NFO'
    render(<PlaceOrderDialog {...nifty} />)
    expect(screen.getByText(/No price for this contract: No replay bar/)).toBeInTheDocument()
  })

  it('lets the chart route place without a key in the auth store', async () => {
    storedApiKey = null
    const place = vi.fn(async () => ({ orderId: 'ORD-3' }))
    const onSuccess = vi.fn()
    render(<PlaceOrderDialog {...nifty} place={place} onSuccess={onSuccess} />)
    const button = screen.getByRole('button', { name: 'Place BUY Order' })
    expect(button).toBeEnabled()
    await userEvent.click(button)
    await waitFor(() => expect(onSuccess).toHaveBeenCalledWith('ORD-3'))
  })

  it('keeps the API post disabled without a key in the auth store', () => {
    storedApiKey = null
    render(<PlaceOrderDialog {...nifty} />)
    expect(screen.getByRole('button', { name: 'Place BUY Order' })).toBeDisabled()
  })

  it('shows the lots a units quantity stands for, over the same total', () => {
    render(<PlaceOrderDialog {...nifty} />)
    expect(screen.getByRole('spinbutton')).toHaveValue(2)
    expect(screen.getByText('Total qty: 150')).toBeInTheDocument()
  })

  it('sends the confirmed order through the caller route and never the API', async () => {
    const place = vi.fn(async () => ({ orderId: 'ORD-1' }))
    const onSuccess = vi.fn()
    render(<PlaceOrderDialog {...nifty} place={place} onSuccess={onSuccess} />)
    await userEvent.click(screen.getByRole('button', { name: 'Place BUY Order' }))
    await waitFor(() => expect(onSuccess).toHaveBeenCalledWith('ORD-1'))
    expect(place).toHaveBeenCalledWith({
      symbol: 'NIFTY28MAR2420800CE',
      exchange: 'NFO',
      action: 'BUY',
      quantity: 150,
      pricetype: 'MARKET',
      product: 'NRML',
    })
    expect(placeOrder).not.toHaveBeenCalled()
  })

  it('shows the route refusal and keeps the ticket open', async () => {
    const reason = 'caller expects live mode but the OpenAlgo server is in analyzer mode'
    const place = vi.fn(async () => {
      throw new Error(reason)
    })
    const onError = vi.fn()
    const onOpenChange = vi.fn()
    render(
      <PlaceOrderDialog {...nifty} place={place} onError={onError} onOpenChange={onOpenChange} />
    )
    await userEvent.click(screen.getByRole('button', { name: 'Place BUY Order' }))
    await waitFor(() => expect(onError).toHaveBeenCalledWith(reason))
    expect(showToast.refusal).toHaveBeenCalledWith(nifty.symbol, reason, 'orders')
    expect(onOpenChange).not.toHaveBeenCalled()
    expect(placeOrder).not.toHaveBeenCalled()
  })

  it('says a queued order is queued and will not send it again', async () => {
    placeOrder.mockResolvedValue({
      status: 'success',
      mode: 'semi_auto',
      message: 'Order queued for approval in Action Center',
    } as never)
    vi.mocked(showToast.error).mockClear()
    const onError = vi.fn()
    render(<PlaceOrderDialog {...nifty} onError={onError} />)
    const button = screen.getByRole('button', { name: 'Place BUY Order' })
    await userEvent.click(button)
    expect(await screen.findByRole('alert')).toHaveTextContent('Queued for approval')
    expect(button).toBeDisabled()
    expect(showToast.error).not.toHaveBeenCalled()
    expect(onError).not.toHaveBeenCalled()
  })

  it('locks the ticket when the reply is lost', async () => {
    placeOrder.mockRejectedValue(new Error('Network Error'))
    render(<PlaceOrderDialog {...nifty} />)
    const button = screen.getByRole('button', { name: 'Place BUY Order' })
    await userEvent.click(button)
    expect(await screen.findByRole('alert')).toHaveTextContent('may have been placed')
    expect(button).toBeDisabled()
  })

  it('posts through the API with the key and strategy when no route is given', async () => {
    placeOrder.mockResolvedValue({ status: 'success', orderid: 'ORD-2' } as never)
    const onSuccess = vi.fn()
    render(<PlaceOrderDialog {...nifty} onSuccess={onSuccess} />)
    await userEvent.click(screen.getByRole('button', { name: 'Place BUY Order' }))
    await waitFor(() => expect(onSuccess).toHaveBeenCalledWith('ORD-2'))
    expect(placeOrder).toHaveBeenCalledWith(
      expect.objectContaining({
        apikey: 'test-api-key',
        strategy: 'chart-trading',
        quantity: 150,
      })
    )
  })

  it('renders inside the container it is given', () => {
    const host = document.createElement('div')
    host.id = 'fullscreen-pane'
    document.body.appendChild(host)
    try {
      render(<PlaceOrderDialog {...nifty} container={host} />)
      expect(host.querySelector('[role="dialog"]')).not.toBeNull()
    } finally {
      host.remove()
    }
  })
})

describe('a GTT from the ticket', () => {
  const gtt = vi.mocked(tradingApi.placeGttOrder)
  const sbin = { open: true, onOpenChange: () => {}, symbol: 'SBIN', exchange: 'NSE' }

  beforeEach(() => {
    storedApiKey = 'test-api-key'
    gtt.mockReset().mockResolvedValue({ status: 'success', trigger_id: 'GTT-1' })
  })

  const setTrigger = async (value: string) => {
    const box = screen.getByLabelText('Trigger Price')
    await userEvent.clear(box)
    await userEvent.type(box, value)
  }

  it('places a sell stop below the last price as a falling trigger, never as a day order', async () => {
    const onOpenChange = vi.fn()
    render(
      <PlaceOrderDialog
        {...sbin}
        action="SELL"
        product="MIS"
        quantity={10}
        onOpenChange={onOpenChange}
      />
    )
    await userEvent.click(screen.getByRole('button', { name: 'GTT' }))
    await setTrigger('90')
    await userEvent.click(screen.getByRole('button', { name: 'Place SELL GTT' }))
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false))
    expect(gtt).toHaveBeenCalledWith({
      apikey: 'test-api-key',
      strategy: 'OptionChain',
      trigger_type: 'SINGLE',
      exchange: 'NSE',
      symbol: 'SBIN',
      action: 'SELL',
      product: 'CNC',
      quantity: 10,
      pricetype: 'MARKET',
      price: 0,
      triggerprice_sl: 90,
    })
    expect(showToast.gttPlaced).toHaveBeenCalledWith('SBIN', 'GTT-1', 'orders')
    expect(tradingApi.placeOrder).not.toHaveBeenCalled()
  })

  it('sends a trigger above the last price as a rising one', async () => {
    render(<PlaceOrderDialog {...sbin} />)
    await userEvent.click(screen.getByRole('button', { name: 'GTT' }))
    await setTrigger('110')
    await userEvent.click(screen.getByRole('button', { name: 'Place BUY GTT' }))
    await waitFor(() => expect(gtt).toHaveBeenCalled())
    expect(gtt.mock.calls[0][0]).toMatchObject({ triggerprice_tg: 110 })
    expect(gtt.mock.calls[0][0]).not.toHaveProperty('triggerprice_sl')
  })

  it('does not send a trigger at the last price', async () => {
    render(<PlaceOrderDialog {...sbin} />)
    await userEvent.click(screen.getByRole('button', { name: 'GTT' }))
    await setTrigger('100')
    expect(screen.getByRole('button', { name: 'Place BUY GTT' })).toBeDisabled()
  })

  it('is not offered where the caller sends the order itself', () => {
    render(<PlaceOrderDialog {...sbin} place={vi.fn()} />)
    expect(screen.queryByRole('button', { name: 'GTT' })).toBeNull()
  })
})

describe('typing a quantity', () => {
  beforeEach(() => {
    placeOrder.mockReset()
    storedApiKey = 'test-api-key'
    quoteError = null
  })

  it('keeps the units typed, not a lot-rounded figure built up key by key', async () => {
    render(<PlaceOrderDialog {...nifty} />)
    await userEvent.click(screen.getByRole('button', { name: /units|shares|qty/i }))
    const box = screen.getByRole('spinbutton', { name: /quantity/i })
    await userEvent.clear(box)
    await userEvent.type(box, '225')
    expect(box).toHaveValue(225)
  })

  it('does not put a 1 in front of the shares typed into an emptied box', async () => {
    render(
      <PlaceOrderDialog
        {...nifty}
        symbol="SBIN"
        exchange="NSE"
        product="CNC"
        quantity={70}
        lotSize={1}
      />
    )
    const box = screen.getByRole('spinbutton', { name: /quantity/i })
    await userEvent.clear(box)
    await userEvent.type(box, '5')
    expect(box).toHaveValue(5)
  })
})

describe('a quantity that is not whole lots', () => {
  it('cannot be placed until the box is left, which rounds it', async () => {
    placeOrder.mockReset()
    storedApiKey = 'test-api-key'
    render(<PlaceOrderDialog {...nifty} />)
    await userEvent.click(screen.getByRole('button', { name: /units|shares|qty/i }))
    const box = screen.getByRole('spinbutton', { name: /quantity/i })
    await userEvent.clear(box)
    await userEvent.type(box, '100')
    expect(screen.getByRole('button', { name: 'Place BUY Order' })).toBeDisabled()
    await userEvent.tab()
    expect(box).toHaveValue(75)
    expect(screen.getByRole('button', { name: 'Place BUY Order' })).toBeEnabled()
  })
})

describe('an order composed before a replay re-arm', () => {
  beforeEach(() => {
    storedApiKey = 'test-api-key'
    placeOrder.mockReset().mockResolvedValue({ status: 'success', orderid: 'O1' })
    useBrokerStore.setState({ capabilities: { broker_name: 'stock_simulator' } as never })
  })

  it('names the pass the ticket opened under, not the one running when it is sent', async () => {
    replayPass = 'sim_a_e1'
    const view = render(<PlaceOrderDialog {...nifty} />)
    await screen.findByRole('button', { name: /Place BUY Order/ })

    replayPass = 'sim_a_e2' // the replay was re-armed while the form stayed open
    view.rerender(<PlaceOrderDialog {...nifty} />)
    await userEvent.click(screen.getByRole('button', { name: /Place BUY Order/ }))

    await waitFor(() => expect(placeOrder).toHaveBeenCalled())
    expect(placeOrder.mock.calls[0][0]).toMatchObject({ replay_pass: 'sim_a_e1' })
    useBrokerStore.setState({ capabilities: null })
    replayPass = undefined
  })
})
