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

const WARNING = 'SL SELL 10 SBIN is still resting'

describe('what a close left resting (D696)', () => {
  it('is shown from the socket event, under the same id as the reply to a press', () => {
    vi.spyOn(window.HTMLMediaElement.prototype, 'play').mockResolvedValue()
    useAuthStore.setState({ isAuthenticated: true })
    renderHook(() => useSocket(), { wrapper: MemoryRouter })

    testSocket.push('close_position_event', {
      status: 'success',
      message: 'Done',
      warning: WARNING,
    })
    testSocket.push('analyzer_update', {
      request: { api_type: 'closeposition' },
      response: { status: 'success', message: 'Done', warning: WARNING },
    })
    showToast.leftover(WARNING)

    const calls = vi.mocked(toast.warning).mock.calls
    expect(calls).toHaveLength(3)
    for (const call of calls) expect(call).toEqual([WARNING, { id: WARNING }])
  })
})
