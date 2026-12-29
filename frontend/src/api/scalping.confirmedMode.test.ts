import { beforeEach, describe, expect, it, vi } from 'vitest'
import { webClient } from '@/api/client'
import { scalpingApi } from '@/api/scalping'
import { useThemeStore } from '@/stores/themeStore'

vi.mock('@/api/client', () => ({ apiClient: { post: vi.fn() }, webClient: { post: vi.fn() } }))

const post = vi.mocked(webClient.post)
const order = () =>
  scalpingApi.placeOrder({
    symbol: 'INFY',
    exchange: 'NSE',
    action: 'BUY',
    quantity: 1,
    product: 'MIS',
  })

beforeEach(() => {
  post.mockReset().mockResolvedValue({ data: { status: 'success' } })
})

describe('a scalping entry carries the mode the screen shows', () => {
  it.each([
    ['analyzer', true],
    ['live', undefined],
  ] as const)('%s', async (appMode, expected) => {
    useThemeStore.setState({ appMode })
    await order()
    expect((post.mock.calls[0][1] as { require_analyze?: boolean }).require_analyze).toBe(expected)
  })
})
