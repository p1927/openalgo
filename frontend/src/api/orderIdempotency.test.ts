import { beforeEach, describe, expect, it, vi } from 'vitest'
import { executeWorkflow } from '@/api/flow'
import { scalpingApi } from '@/api/scalping'
import { sendConfirmedOrder, tradingApi } from '@/api/trading'
import { orderFeedFetch } from '@/lib/trading/terminal'
import { showToast } from '@/utils/toast'
import { apiClient, webClient } from './client'

vi.mock('./client', () => ({ apiClient: { post: vi.fn() }, webClient: { post: vi.fn() } }))
vi.mock('@/utils/toast', () => ({ showToast: { info: vi.fn(), error: vi.fn() } }))

const post = vi.mocked(apiClient.post)
const lost = () => Object.assign(new Error('Network Error'), { response: undefined })
const status = (code: number, data: object = {}) =>
  Object.assign(new Error(), { response: { status: code, data } })
const ok = (data: object = {}) => ({ data: { status: 'success', ...data } })
const keys = () =>
  post.mock.calls.map((call) => (call[1] as { idempotency_key: string }).idempotency_key)

let symbol = 0
const order = () => ({ symbol: `S${symbol}`, action: 'BUY', quantity: 1 })
const send = () => sendConfirmedOrder('/placeorder', order())

beforeEach(() => {
  symbol += 1
  post.mockReset()
  vi.mocked(showToast.info).mockReset()
})

describe('idempotency key per order intent', () => {
  it.each([
    ['no reply', lost()],
    ['a lost broker reply', status(502)],
  ])('goes again under the same key after %s', async (_name, error) => {
    post.mockRejectedValueOnce(error).mockResolvedValue(ok({ replayed: true }))
    await expect(send()).rejects.toThrow()
    await send()
    expect(keys()[1]).toBe(keys()[0])
    expect(showToast.info).toHaveBeenCalledOnce()
    await send() // the replay was read: the next one is a new order
    expect(keys()[2]).not.toBe(keys()[0])
  })

  it('takes a new key for every order that was answered, refused ones included', async () => {
    post.mockResolvedValueOnce(ok()).mockRejectedValueOnce(status(400)).mockResolvedValue(ok())
    await send()
    await expect(send()).rejects.toThrow()
    await send()
    expect(new Set(keys()).size).toBe(3)
    expect(keys()[0]).toBeTruthy()
  })

  it('never gives two sends running at once the same key', async () => {
    post.mockResolvedValue(ok())
    await Promise.all([send(), send()])
    expect(new Set(keys()).size).toBe(2)
  })

  it('keeps the key when a basket reply leaves a leg unclear', async () => {
    post.mockResolvedValue(ok({ results: [{ status: 'error', outcome_unknown: true }] }))
    const basket = () => sendConfirmedOrder('/basketorder', { orders: [order()] })
    await basket()
    await basket()
    expect(keys()[0]).toBeTruthy()
    expect(keys()[1]).toBe(keys()[0])
  })

  it('counts a scalping retry at a new price as the same order', async () => {
    const web = vi.mocked(webClient.post)
    web.mockReset().mockRejectedValueOnce(lost()).mockResolvedValue(ok())
    const scalp = (ltp: number) =>
      sendConfirmedOrder('/scalping/api/order', { ...order(), ltp }, webClient)
    await expect(scalp(10)).rejects.toThrow()
    await scalp(11)
    const sent = web.mock.calls.map((c) => (c[1] as { idempotency_key: string }).idempotency_key)
    expect(sent[0]).toBeTruthy()
    expect(sent[1]).toBe(sent[0])
  })

  it('places a GTT again under the same key after no reply', async () => {
    post.mockRejectedValueOnce(lost()).mockResolvedValue(ok())
    const gtt = () => sendConfirmedOrder('/placegttorder', order())
    await expect(gtt()).rejects.toThrow()
    await gtt()
    expect(keys()[0]).toBeTruthy()
    expect(keys()[1]).toBe(keys()[0])
  })

  it('adds no key to a route whose server takes none', async () => {
    post.mockResolvedValue(ok())
    await sendConfirmedOrder('/margin', order())
    await send()
    expect(keys()[0]).toBeUndefined()
    expect(keys()[1]).toBeTruthy()
  })
})

describe('Flow Run Now', () => {
  const web = vi.mocked(webClient.post)
  const sent = () =>
    web.mock.calls.map((c) => (c[1] as { idempotency_key: string }).idempotency_key)

  it('repeats its key only while the run itself was never read', async () => {
    web
      .mockReset()
      .mockRejectedValueOnce(lost())
      .mockRejectedValueOnce(status(502, { status: 'error', logs: [] }))
      .mockResolvedValue(ok())
    await expect(executeWorkflow(7)).rejects.toThrow()
    await expect(executeWorkflow(7)).rejects.toThrow()
    await executeWorkflow(7)
    expect(sent()[1]).toBe(sent()[0])
    expect(sent()[2]).not.toBe(sent()[0])
  })
})

describe('the chart trade feed', () => {
  it('sends a placeorder again under the same key after no reply', async () => {
    const fetchMock = vi
      .fn()
      .mockRejectedValueOnce(new TypeError('Failed to fetch'))
      .mockResolvedValue(new Response(JSON.stringify({ status: 'success', orderid: '1' })))
    vi.stubGlobal('fetch', fetchMock)
    const place = () =>
      orderFeedFetch(() => false)('/api/v1/placeorder', {
        method: 'POST',
        body: JSON.stringify(order()),
      })
    await expect(place()).rejects.toThrow()
    await place()
    const sent = fetchMock.mock.calls.map((c) => JSON.parse(c[1].body).idempotency_key)
    expect(sent[0]).toBeTruthy()
    expect(sent[1]).toBe(sent[0])
    vi.unstubAllGlobals()
  })
})

describe('idempotency key on exits, cancels and changes', () => {
  const web = vi.mocked(webClient.post)
  const webKeys = () =>
    web.mock.calls.map((call) => (call[1] as { idempotency_key: string }).idempotency_key)
  const exits: [string, () => Promise<unknown>][] = [
    ['close position', () => tradingApi.closePosition('SBIN', 'NSE', 'MIS')],
    ['close all', () => tradingApi.closeAllPositions()],
    ['cancel', () => tradingApi.cancelOrder('1')],
    ['cancel all', () => tradingApi.cancelAllOrders()],
    ['modify', () => tradingApi.modifyOrder('1', {} as never)],
    ['cancel GTT', () => tradingApi.cancelGttOrder('1')],
    ['modify GTT', () => tradingApi.modifyGttOrder('1', {} as never)],
    ['scalping close', () => scalpingApi.closeLeg({ symbol: 'SBIN' } as never)],
    ['scalping close all', () => scalpingApi.closeAll()],
    ['scalping cancel all', () => scalpingApi.cancelAll()],
  ]

  beforeEach(() => web.mockReset())

  it.each(exits)('%s goes again under the same key when no reply came', async (_name, exit) => {
    web.mockRejectedValueOnce(lost()).mockResolvedValue(ok({ replayed: true }))
    await expect(exit()).rejects.toThrow()
    await exit()
    await exit()
    expect(webKeys()[0]).toBeTruthy()
    expect(webKeys()[1]).toBe(webKeys()[0])
    expect(webKeys()[2]).not.toBe(webKeys()[0])
  })

  it.each([
    ['a refusal', status(400, { status: 'error' })],
    ['a failure the server answered', status(500, { status: 'error' })],
    ['a stored answer sent back', status(502, { replayed: true, outcome_unknown: true })],
  ])('lets a failed exit be sent again after %s', async (_name, error) => {
    web.mockRejectedValueOnce(error).mockResolvedValue(ok())
    await expect(tradingApi.closePosition('INFY', 'NSE', 'MIS')).rejects.toThrow()
    await tradingApi.closePosition('INFY', 'NSE', 'MIS')
    expect(webKeys()[0]).toBeTruthy()
    expect(webKeys()[1]).not.toBe(webKeys()[0])
  })
})

describe('a position Close pressed again before its reply', () => {
  const web = vi.mocked(webClient.post)
  // A long (sold) and a short (bought back) go the same route, so one is named each way.
  const close = (name: string) => tradingApi.closePosition(name, 'NFO', 'NRML', 'live')
  const slow = () => {
    let answer: (value: unknown) => void = () => {}
    let fail: (error: unknown) => void = () => {}
    web.mockImplementationOnce(
      () =>
        new Promise((resolve, reject) => {
          answer = resolve
          fail = reject
        })
    )
    return { answer: () => answer(ok()), fail: () => fail(status(500, { status: 'error' })) }
  }

  beforeEach(() => {
    web.mockReset().mockResolvedValue(ok())
    vi.useRealTimers()
  })

  it.each(['LONG', 'SHORT'])('sends one exit and says so (%s)', async (name) => {
    const reply = slow()
    const first = close(name)
    const second = await close(name)
    expect(second.status).toBe('error')
    expect(second.message).toContain('not sent again')
    expect(web).toHaveBeenCalledTimes(1)
    await close(`${name}-OTHER`) // another position is never held
    expect(web).toHaveBeenCalledTimes(2)
    reply.answer()
    await first
    await close(name) // a repeat after the reply is read goes
    expect(web).toHaveBeenCalledTimes(3)
  })

  it('frees the position when the first Close fails', async () => {
    const reply = slow()
    const first = close('FAILED')
    expect((await close('FAILED')).status).toBe('error')
    reply.fail()
    await expect(first).rejects.toThrow()
    await close('FAILED')
    expect(web).toHaveBeenCalledTimes(2)
  })

  it('does not hold an exit back behind a reply that never comes', async () => {
    vi.useFakeTimers()
    web.mockImplementationOnce(() => new Promise(() => {}))
    void close('HUNG')
    vi.advanceTimersByTime(29_000)
    expect((await close('HUNG')).status).toBe('error')
    vi.advanceTimersByTime(2_000)
    expect((await close('HUNG')).status).toBe('success')
    expect(web).toHaveBeenCalledTimes(2)
    vi.useRealTimers()
  })
})
