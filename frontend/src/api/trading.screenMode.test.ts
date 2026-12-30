import { beforeEach, describe, expect, it, vi } from 'vitest'
import { webClient } from '@/api/client'
import { scalpingApi } from '@/api/scalping'
import { tradingApi } from '@/api/trading'
import { useThemeStore } from '@/stores/themeStore'

vi.mock('@/api/client', () => ({
  apiClient: { post: vi.fn() },
  webClient: { post: vi.fn(), delete: vi.fn(), get: vi.fn() },
}))

const post = vi.mocked(webClient.post)
const del = vi.mocked(webClient.delete)
const sync = vi.fn()
const leg = { symbol: 'NIFTY', exchange: 'NFO', product: 'NRML' }

const posted: [string, () => Promise<unknown>][] = [
  ['cancel', () => tradingApi.cancelOrder('1')],
  ['cancel all', () => tradingApi.cancelAllOrders()],
  ['modify', () => tradingApi.modifyOrder('1', {} as never)],
  ['close', () => tradingApi.closePosition('INFY', 'NSE', 'CNC')],
  ['close all', () => tradingApi.closeAllPositions()],
  ['GTT cancel', () => tradingApi.cancelGttOrder('1')],
  ['GTT modify', () => tradingApi.modifyGttOrder('1', {} as never)],
  ['scalping cancel all', () => scalpingApi.cancelAll()],
  ['scalping close all', () => scalpingApi.closeAll()],
  ['scalping close leg', () => scalpingApi.closeLeg(leg as never)],
  ['stop save', () => scalpingApi.saveSL(leg as never)],
  ['stop arm again', () => scalpingApi.armAgain('NIFTY', 'NFO', 'NRML')],
]

beforeEach(() => {
  post.mockReset().mockResolvedValue({ data: { status: 'success' } })
  del.mockReset().mockResolvedValue({ data: { status: 'success' } })
  sync.mockReset()
  useThemeStore.setState({ appMode: 'analyzer', syncAppMode: sync })
})

describe.each(posted)('%s', (_name, send) => {
  it.each([
    ['analyzer', 'sandbox'],
    ['live', 'live'],
  ] as const)('says the screen showed %s', async (appMode, mode) => {
    useThemeStore.setState({ appMode })
    await send()
    expect(post.mock.calls[0][1]).toMatchObject({ mode })
  })

  it('brings the screen up to date when the server is in the other mode', async () => {
    post.mockRejectedValue({ response: { status: 409, data: { code: 'mode_changed' } } })
    await expect(send()).rejects.toBeTruthy()
    expect(sync).toHaveBeenCalled()
  })
})

it('says the mode when a stop is removed', async () => {
  await scalpingApi.deleteSL('NIFTY', 'NFO', 'NRML')
  expect(del.mock.calls[0][1]).toMatchObject({ data: { mode: 'sandbox' } })
})

it('keeps the mode a screen names for one book', async () => {
  await tradingApi.closePosition('INFY', 'NSE', 'CNC', 'live')
  expect(post.mock.calls[0][1]).toMatchObject({ mode: 'live' })
})
