import { beforeEach, describe, expect, it, vi } from 'vitest'
import { oiProfileApi } from '@/api/oi-profile'
import { STALE_TITLE } from '@/components/ui/stale-mark'
import { useBrokerStore } from '@/stores/brokerStore'
import { render, screen, waitFor } from '@/test/test-utils'
import type { OptionChainResponse, OptionData, OptionStrike } from '@/types/option-chain'
import OptionChain from './OptionChain'

/**
 * The PCR card of the option chain page, worked from the chain it is served.
 * Calls 12,00,000 + 30,00,000 = 42,00,000 and puts 24,00,000 + 15,00,000 =
 * 39,00,000 give 0.9286, written 0.93.
 */

const useOptionChainLive = vi.fn()

vi.mock('@/hooks/useOptionChainLive', () => ({
  useOptionChainLive: (...a: unknown[]) => useOptionChainLive(...a),
}))
vi.mock('@/hooks/useSupportedExchanges', () => {
  const exchanges = [{ value: 'NFO', label: 'NFO' }]
  const value = {
    toolsFnoExchanges: exchanges,
    defaultToolsFnoExchange: 'NFO',
    defaultUnderlyings: { NFO: ['NIFTY'] },
  }
  return { useSupportedExchanges: () => value }
})
vi.mock('@/api/oi-profile', () => ({
  oiProfileApi: {
    getUnderlyings: vi.fn().mockResolvedValue({ status: 'success', underlyings: ['NIFTY'] }),
    getExpiries: vi.fn().mockResolvedValue({ status: 'success', expiries: ['29-DEC-26'] }),
  },
}))
vi.mock('@/components/trading', () => ({ PlaceOrderDialog: () => null }))
vi.mock('@/utils/toast', () => ({
  showToast: { error: vi.fn(), success: vi.fn(), warning: vi.fn(), info: vi.fn() },
}))

function leg(symbol: string, oi: number): OptionData {
  return {
    symbol,
    label: '',
    ltp: 100,
    bid: 99.95,
    ask: 100.05,
    bid_qty: 75,
    ask_qty: 75,
    open: 100,
    high: 100,
    low: 100,
    prev_close: 100,
    volume: 1_000,
    oi,
    lotsize: 75,
    tick_size: 0.05,
  }
}

function strike(at: number, callOi: number, putOi: number): OptionStrike {
  return {
    strike: at,
    ce: leg(`NIFTY29DEC26${at}CE`, callOi),
    pe: leg(`NIFTY29DEC26${at}PE`, putOi),
  }
}

function served(chain: OptionStrike[]): OptionChainResponse {
  return {
    status: 'success',
    underlying: 'NIFTY',
    underlying_symbol: 'NIFTY',
    underlying_exchange: 'NSE_INDEX',
    underlying_ltp: 25752.8,
    underlying_prev_close: 25700,
    expiry_date: '29DEC26',
    atm_strike: 25750,
    chain,
  }
}

function serve(chain: OptionStrike[]): void {
  useOptionChainLive.mockReturnValue({
    data: served(chain),
    isLoading: false,
    isConnected: true,
    isStreaming: false,
    isPaused: false,
    error: null,
    lastUpdate: new Date(),
    streamingSymbols: 0,
    refetch: vi.fn(),
  })
}

beforeEach(() => {
  useOptionChainLive.mockReset()
})

describe('Option chain PCR', () => {
  it('is put OI over call OI', () => {
    serve([strike(25700, 1_200_000, 2_400_000), strike(25750, 3_000_000, 1_500_000)])

    render(<OptionChain />)

    expect(screen.getByText('PCR: 0.93')).toBeInTheDocument()
  })

  it('reads as a dash with no call OI, not as a ratio of 0', () => {
    serve([strike(25700, 0, 2_400_000), strike(25750, 0, 1_500_000)])

    render(<OptionChain />)

    expect(screen.getByText('PCR: -')).toBeInTheDocument()
    expect(screen.queryByText('PCR: 0.00')).not.toBeInTheDocument()
  })
})

describe('Option chain with no listed expiry', () => {
  it('says so instead of drawing an empty chain', async () => {
    vi.mocked(oiProfileApi.getExpiries).mockResolvedValueOnce({ status: 'success', expiries: [] })
    useOptionChainLive.mockReturnValue({
      data: null,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    render(<OptionChain />)

    expect(await screen.findByText(/No option expiry is listed for NIFTY on/)).toBeInTheDocument()
  })
})

describe('a leg priced from an earlier session (replay)', () => {
  it('is marked and explained, not shown as a current price', async () => {
    const row = strike(100, 1, 1)
    row.ce = { ...(row.ce as OptionData), ltp: 143, stale: true }
    serve([row])
    render(<OptionChain />)
    expect((await screen.findAllByTitle(STALE_TITLE))[0].parentElement).toHaveTextContent('143')
    expect(screen.getByText(/that contract has no recent trade/i)).toBeInTheDocument()
  })
})

describe('opening a strike on a phone', () => {
  it('brings the detail row with its B and S into view', async () => {
    const scrolled: Element[] = []
    const spy = vi
      .spyOn(window.HTMLElement.prototype, 'scrollIntoView')
      .mockImplementation(function (this: HTMLElement) {
        scrolled.push(this)
      })
    serve([strike(25700, 1, 1)])
    render(<OptionChain />)

    const button = await screen.findByRole('button', { name: '25700' })
    button.focus()

    await waitFor(() => expect(scrolled).toEqual([button.closest('tbody')?.lastElementChild]))
    spy.mockRestore()
    useBrokerStore.setState({ capabilities: null })
  }, 15000)
})

describe('Option chain while the replay moves to another day', () => {
  it.each([
    { from: 'another day', first: { mode: 'replay', clock: { replay_date: '2026-09-24' } } },
    // Opened while stopped: what the lookup answered then is no day's list.
    { from: 'a stopped simulator', first: { mode: 'off' } },
  ])('loads the expiries again after $from', async ({ first }) => {
    useOptionChainLive.mockReturnValue({ data: null, refetch: vi.fn(), streamingSymbols: [] })
    useBrokerStore.setState({ capabilities: { broker_name: 'stock_simulator' } as never })
    let simulator: object = first
    const spy = vi.spyOn(globalThis, 'fetch').mockImplementation(
      async () =>
        ({
          ok: true,
          json: async () => ({ status: 'success', simulator }),
        }) as Response
    )
    const getExpiries = vi.mocked(oiProfileApi.getExpiries)
    getExpiries.mockClear()
    render(<OptionChain />)
    await waitFor(() => expect(spy).toHaveBeenCalled())
    await waitFor(() => expect(getExpiries).toHaveBeenCalledTimes(1))
    simulator = { mode: 'replay', clock: { replay_date: '2026-10-19' } }
    await waitFor(() => expect(getExpiries).toHaveBeenCalledTimes(2), { timeout: 8000 })
    spy.mockRestore()
    useBrokerStore.setState({ capabilities: null })
  }, 15000)
})
