import { beforeEach, describe, expect, it, vi } from 'vitest'
import { apiClient } from '@/api/client'
import { tradingApi } from '@/api/trading'
import { useThemeStore } from '@/stores/themeStore'

vi.mock('@/api/client', () => ({ apiClient: { post: vi.fn() }, webClient: { post: vi.fn() } }))

const post = vi.mocked(apiClient.post)
const sync = vi.fn()

const single = () =>
  tradingApi.placeOrder({
    apikey: 'k',
    strategy: 's',
    exchange: 'NSE',
    symbol: 'INFY',
    action: 'BUY',
    quantity: 1,
    product: 'CNC',
    pricetype: 'MARKET',
  })
const basket = () => tradingApi.placeBasketOrder('k', 's', [])
const body = () => post.mock.calls[0][1] as Record<string, unknown>

beforeEach(() => {
  post.mockReset().mockResolvedValue({ data: { status: 'success' } })
  sync.mockReset()
  useThemeStore.setState({ appMode: 'analyzer', syncAppMode: sync })
})

describe.each([
  ['single order', single],
  ['basket', basket],
])('%s carries the mode the screen shows', (_name, send) => {
  it('tells the server a confirm made in Analyze mode must stay paper', async () => {
    await send()
    expect(body().require_analyze).toBe(true)
  })

  it('leaves a live confirm as it is', async () => {
    useThemeStore.setState({ appMode: 'live' })
    await send()
    expect(body()).not.toHaveProperty('require_analyze')
  })

  it('brings the screen up to date when the server has switched to live', async () => {
    post.mockRejectedValue({ response: { status: 409 } })
    await expect(send()).rejects.toBeTruthy()
    expect(sync).toHaveBeenCalled()
  })
})
