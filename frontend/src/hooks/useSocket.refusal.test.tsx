import { renderHook } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { toast } from 'sonner'
import { describe, expect, it, vi } from 'vitest'
import { useAuthStore } from '@/stores/authStore'
import { testSocket } from '@/test/fakeSocket'
import { showToast } from '@/utils/toast'
import { useSocket } from './useSocket'

vi.mock('socket.io-client', async () => {
  const { testSocket } = await import('@/test/fakeSocket')
  return { io: () => ({ ...testSocket, disconnect: vi.fn() }) }
})
vi.mock('sonner', () => ({
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
}))

const SYMBOL = 'SBIN'
const REASON = 'Trigger price must be below the last price for a SELL stop'

describe('a refused order', () => {
  it('is one toast: the socket event and the reply to the ticket share an id', () => {
    vi.spyOn(window.HTMLMediaElement.prototype, 'play').mockResolvedValue()
    useAuthStore.setState({ isAuthenticated: true })
    renderHook(() => useSocket(), { wrapper: MemoryRouter })

    testSocket.push('analyzer_update', {
      request: { api_type: 'placeorder', symbol: SYMBOL },
      response: { status: 'error', message: REASON },
    })
    showToast.refusal(SYMBOL, REASON, 'orders')

    const id = `refusal:${SYMBOL}:${REASON}`
    expect(vi.mocked(toast.error).mock.calls).toEqual([
      [`${SYMBOL} - Error: ${REASON}`, { id }],
      [REASON, { id }],
    ])
  })
})
