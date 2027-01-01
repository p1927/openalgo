import { beforeEach, describe, expect, it, vi } from 'vitest'

const post = vi.hoisted(() => vi.fn())
vi.mock('./client', () => ({ apiClient: {}, authClient: {}, webClient: { post } }))

import { tradingApi } from './trading'

/** The request as it leaves the browser, less its one-off idempotency key. */
const sent = () =>
  post.mock.calls.map(
    ([url, body]) => `${url} ${JSON.stringify({ ...body, idempotency_key: undefined })}`
  )

describe('the mode a close is meant for', () => {
  beforeEach(() => {
    post.mockReset().mockResolvedValue({ data: { status: 'success' } })
  })

  it('goes with the request when the caller names it', async () => {
    await tradingApi.closePosition('SBIN', 'NSE', 'MIS', 'sandbox')
    await tradingApi.closeAllPositions('live')
    expect(sent()).toEqual([
      '/close_position {"symbol":"SBIN","exchange":"NSE","product":"MIS","mode":"sandbox"}',
      '/close_all_positions {"mode":"live"}',
    ])
  })

  it('is the one the screen shows when the caller does not', async () => {
    await tradingApi.closePosition('SBIN', 'NSE', 'MIS')
    await tradingApi.closeAllPositions()
    expect(sent()).toEqual([
      '/close_position {"symbol":"SBIN","exchange":"NSE","product":"MIS","mode":"sandbox"}',
      '/close_all_positions {"mode":"sandbox"}',
    ])
  })
})

describe('a repeat press before the first is answered', () => {
  beforeEach(() => {
    post.mockReset()
  })

  it.each([
    ['cancel', () => tradingApi.cancelOrder('42'), '/cancel_order'],
    ['cancel all', () => tradingApi.cancelAllOrders(), '/cancel_all_orders'],
    [
      'modify',
      () =>
        tradingApi.modifyOrder('42', {
          symbol: 'SBIN',
          exchange: 'NSE',
          action: 'BUY',
          product: 'MIS',
          pricetype: 'LIMIT',
          quantity: 1,
          price: 1,
        }),
      '/modify_order',
    ],
  ])('sends %s once, then again after the reply', async (_n, press, url) => {
    let answer: (v: unknown) => void = () => {}
    post.mockReturnValueOnce(
      new Promise((r) => {
        answer = r
      })
    )
    const first = press()
    const second = await press()
    expect(second.status).toBe('error')
    expect(post).toHaveBeenCalledTimes(1)
    answer({ data: { status: 'success' } })
    await first
    post.mockResolvedValue({ data: { status: 'success' } })
    await press()
    expect(post).toHaveBeenCalledTimes(2)
    expect(post.mock.calls[1][0]).toBe(url)
  })

  it('does not hold back a different order', async () => {
    post.mockReturnValue(new Promise(() => {}))
    void tradingApi.cancelOrder('1')
    void tradingApi.cancelOrder('2')
    expect(post).toHaveBeenCalledTimes(2)
  })
})
