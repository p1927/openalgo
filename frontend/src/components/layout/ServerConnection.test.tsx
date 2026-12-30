import { act, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { chartinkApi } from '@/api/chartink'
import { webClient } from '@/api/client'
import { activateWorkflow, deactivateWorkflow, enableWebhook, executeWorkflow } from '@/api/flow'
import * as runner from '@/api/openscriptRunner'
import { pythonStrategyApi } from '@/api/python-strategy'
import {
  closeAll,
  killSwitch,
  setLiveEnabled,
  startRun,
  stopRun,
  unlockWebhook,
} from '@/api/strategy_module'
import { sendConfirmedOrder, tradingApi } from '@/api/trading'
import { useOrderEventRefresh } from '@/hooks/useOrderEventRefresh'
import { orderFeedFetch } from '@/lib/trading/terminal'
import { NOT_SENT, useServerStore } from '@/stores/serverStore'
import { CHECK_EVERY_MS, CHECK_TIMEOUT_MS, ServerConnection } from './ServerConnection'

// Trade D950: a server that stops answering is said on screen, nothing is opened against it, and
// screens read again when it is back.
describe('ServerConnection', () => {
  const healthy = () => Promise.resolve(new Response(JSON.stringify({ status: 'pass' })))
  const fetchMock = vi.fn<typeof fetch>()

  beforeEach(() => {
    vi.useFakeTimers()
    fetchMock.mockReset()
    vi.stubGlobal('fetch', fetchMock)
    useServerStore.setState({ lostSince: null, recoveries: 0 })
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
    useServerStore.setState({ lostSince: null, recoveries: 0 })
  })

  const pass = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms))

  it.each([
    ['refused', () => Promise.reject(new TypeError('refused'))],
    ['500 page', () => Promise.resolve(new Response('<h1>500</h1>', { status: 500 }))],
    [
      'hung',
      (_: unknown, init?: RequestInit) =>
        new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener('abort', () => reject(new Error('aborted')))
        }),
    ],
  ])('says so when the server is %s, and clears when it answers again', async (_name, broken) => {
    const reread = vi.fn()
    function Book() {
      useOrderEventRefresh(reread)
      return null
    }
    fetchMock.mockImplementation(healthy)
    render(
      <>
        <ServerConnection />
        <Book />
      </>
    )
    await pass(0)
    expect(screen.queryByRole('alert')).toBeNull()

    fetchMock.mockImplementation(broken as typeof fetch)
    await pass(CHECK_EVERY_MS + CHECK_TIMEOUT_MS)
    expect(screen.getByRole('alert')).toHaveTextContent('OpenAlgo has not answered since')
    expect(document.documentElement).toHaveAttribute('data-server-lost')

    fetchMock.mockImplementation(healthy)
    await pass(CHECK_EVERY_MS + CHECK_TIMEOUT_MS)
    expect(screen.queryByRole('alert')).toBeNull()
    expect(reread).toHaveBeenCalledTimes(1)
  })

  it('sends no opening order while lost; a close is still tried', async () => {
    useServerStore.setState({ lostSince: 1 })
    const post = vi.fn().mockResolvedValue({ data: { status: 'success', orderid: '1' } })
    const client = { post } as never
    await expect(sendConfirmedOrder('/placeorder', {}, client)).rejects.toThrow(NOT_SENT)
    await expect(tradingApi.placeGttOrder({} as never)).rejects.toThrow(NOT_SENT)
    await expect(
      orderFeedFetch(() => false)('/api/v1/placeorder', { method: 'POST', body: '{}' })
    ).rejects.toThrow(NOT_SENT)
    expect(post).not.toHaveBeenCalled()
    expect(fetchMock).not.toHaveBeenCalled()

    await sendConfirmedOrder('/placeorder', {}, client, true)
    expect(post).toHaveBeenCalledTimes(1)
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ status: 'success', orderid: '2' })))
    await orderFeedFetch(() => false, true)('/api/v1/placeorder', { method: 'POST', body: '{}' })
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('starts and arms no strategy while lost; stop, pause and switching off are still sent', async () => {
    useServerStore.setState({ lostSince: 1 })
    const post = vi.spyOn(webClient, 'post').mockResolvedValue({ data: { data: {} } })
    for (const start of [
      () => startRun(1, 'sandbox'),
      () => setLiveEnabled(1, true),
      () => unlockWebhook(1),
      () => activateWorkflow(1),
      () => executeWorkflow(1),
      () => enableWebhook(1),
      () => pythonStrategyApi.startStrategy('a'),
      () => pythonStrategyApi.scheduleStrategy('a', {} as never),
      () => chartinkApi.toggleStrategy(1, true),
    ])
      await expect(start()).rejects.toThrow(NOT_SENT)
    await expect(runner.startStrategy('a')).rejects.toThrow(NOT_SENT)
    expect(post).not.toHaveBeenCalled()

    for (const stop of [
      () => stopRun(1),
      () => closeAll(1),
      () => killSwitch(1),
      () => setLiveEnabled(1, false),
      () => deactivateWorkflow(1),
      () => pythonStrategyApi.stopStrategy('a'),
      () => chartinkApi.toggleStrategy(1),
      () => runner.pauseStrategy('a'),
      () => runner.closeStrategy('a'),
    ])
      await stop()
    expect(post).toHaveBeenCalledTimes(9)
    post.mockRestore()
  })
})
