import { afterEach, describe, expect, it, vi } from 'vitest'
import { MarketDataManager } from './MarketDataManager'

interface Deferred<T> {
  promise: Promise<T>
  resolve: (value: T) => void
}

function deferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((done) => {
    resolve = done
  })
  return { promise, resolve }
}

interface ManagerHarness {
  fallbackMode: boolean
  apiKey: string | null
  enableFallbackMode: () => Promise<void>
  fetchMarketDataViaRest: () => Promise<void>
  disableFallbackMode: () => void
  startFallbackPolling: () => void
  handleMessage: (event: MessageEvent) => void
}

describe('MarketDataManager fallback sequencing', () => {
  afterEach(() => {
    MarketDataManager.resetInstance()
    vi.unstubAllGlobals()
  })

  it('does not let an old REST fallback session replace a newer WebSocket tick', async () => {
    const response = deferred<Response>()
    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input)
        if (url === '/api/v1/multiquotes') return response.promise
        if (url === '/auth/csrf-token') {
          return Promise.resolve(
            new Response(JSON.stringify({ csrf_token: 'csrf' }), { status: 200 })
          )
        }
        if (url === '/api/websocket/apikey') {
          return Promise.resolve(
            new Response(JSON.stringify({ status: 'success', api_key: 'key' }), { status: 200 })
          )
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })
    )

    const manager = MarketDataManager.getInstance()
    const received: number[] = []
    manager.subscribe('NIFTY13AUG2624600CE', 'NFO', 'Depth', (update) => {
      if (update.data.ltp !== undefined) received.push(update.data.ltp)
    })

    const harness = manager as unknown as ManagerHarness
    harness.fallbackMode = true
    harness.apiKey = 'key'
    const pendingFallback = harness.fetchMarketDataViaRest()

    harness.handleMessage(
      new MessageEvent('message', {
        data: JSON.stringify({
          type: 'market_data',
          symbol: 'NIFTY13AUG2624600CE',
          exchange: 'NFO',
          data: { ltp: 200 },
        }),
      })
    )
    harness.disableFallbackMode()
    const startFallbackPolling = vi
      .spyOn(harness, 'startFallbackPolling')
      .mockImplementation(() => {})
    await harness.enableFallbackMode()
    expect(startFallbackPolling).toHaveBeenCalledOnce()
    response.resolve(
      new Response(
        JSON.stringify({
          status: 'success',
          results: [
            {
              symbol: 'NIFTY13AUG2624600CE',
              exchange: 'NFO',
              data: { ltp: 100 },
            },
          ],
        })
      )
    )
    await pendingFallback

    expect(received).toEqual([200])
    expect(manager.getCachedData('NIFTY13AUG2624600CE', 'NFO')).toMatchObject({
      data: { ltp: 200 },
      updateSource: 'websocket',
    })
  })
})

class FakeSocket {
  static readonly CONNECTING = 0
  static readonly OPEN = 1
  static opened: FakeSocket[] = []
  readyState = 0
  onopen: (() => void) | null = null
  onclose: ((event: { code: number; wasClean: boolean }) => void) | null = null
  onerror: (() => void) | null = null
  onmessage: ((event: { data: string }) => void) | null = null

  constructor() {
    FakeSocket.opened.push(this)
  }

  send(): void {}
  close(): void {}
}

describe('MarketDataManager reconnect', () => {
  let serverUp = true

  function stubServer(): void {
    serverUp = true
    FakeSocket.opened = []
    vi.useFakeTimers()
    vi.stubGlobal('WebSocket', FakeSocket)
    vi.stubGlobal(
      'fetch',
      vi.fn(() =>
        serverUp
          ? Promise.resolve(
              new Response(
                JSON.stringify({ status: 'success', csrf_token: 'c', websocket_url: 'ws://x' })
              )
            )
          : Promise.reject(new Error('server down'))
      )
    )
  }

  afterEach(() => {
    MarketDataManager.resetInstance()
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it('reconnects after the server closes cleanly, and keeps trying while it is down', async () => {
    stubServer()
    await MarketDataManager.getInstance().connect()
    expect(FakeSocket.opened).toHaveLength(1)

    serverUp = false
    FakeSocket.opened[0].onclose?.({ code: 1001, wasClean: true })
    await vi.advanceTimersByTimeAsync(20000)
    expect(FakeSocket.opened).toHaveLength(1)

    serverUp = true
    await vi.advanceTimersByTimeAsync(30000)
    expect(FakeSocket.opened).toHaveLength(2)
  })

  it('pauses a pending retry, so a hidden tab stops knocking', async () => {
    stubServer()
    const manager = MarketDataManager.getInstance()
    await manager.connect()
    FakeSocket.opened[0].onclose?.({ code: 1001, wasClean: true })
    manager.pauseConnection()
    await vi.advanceTimersByTimeAsync(60000)
    expect(FakeSocket.opened).toHaveLength(1)
    await manager.resumeConnection()
    expect(FakeSocket.opened).toHaveLength(2)
  })

  it('takes the replay mark from the latest tick only', async () => {
    stubServer()
    const manager = MarketDataManager.getInstance()
    const seen: (boolean | undefined)[] = []
    manager.subscribe('NIFTY', 'NSE_INDEX', 'LTP', (d) => seen.push(d.data.simulated))
    await manager.connect()
    for (const simulated of [true, undefined]) {
      const data = { ltp: 1, simulated }
      FakeSocket.opened[0].onmessage?.({
        data: JSON.stringify({ type: 'market_data', symbol: 'NIFTY', exchange: 'NSE_INDEX', data }),
      })
    }
    expect(seen.slice(-2)).toEqual([true, undefined])
  })

  it('stays closed after the client disconnects or pauses', async () => {
    stubServer()
    const manager = MarketDataManager.getInstance()
    for (const stop of [() => manager.pauseConnection(), () => manager.disconnect()]) {
      await manager.connect()
      const socket = FakeSocket.opened[FakeSocket.opened.length - 1]
      stop()
      const opened = FakeSocket.opened.length
      socket.onclose?.({ code: 1000, wasClean: true })
      await vi.advanceTimersByTimeAsync(60000)
      expect(FakeSocket.opened).toHaveLength(opened)
    }
  })
})
