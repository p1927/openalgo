import { renderHook } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { describe, expect, it, vi } from 'vitest'
import { useAuthStore } from '@/stores/authStore'
import { useThemeStore } from '@/stores/themeStore'
import { testSocket } from '@/test/fakeSocket'
import { useSocket } from './useSocket'

vi.mock('socket.io-client', async () => {
  const { testSocket } = await import('@/test/fakeSocket')
  return { io: () => ({ ...testSocket, disconnect: vi.fn() }) }
})

describe('a mode switch made elsewhere', () => {
  it('is read again as soon as the server says so', () => {
    const sync = vi.fn()
    useThemeStore.setState({ syncAppMode: sync })
    useAuthStore.setState({ isAuthenticated: true })
    renderHook(() => useSocket(), { wrapper: MemoryRouter })

    testSocket.push('app_mode_changed', { analyze_mode: false })

    expect(sync).toHaveBeenCalled()
  })
})
