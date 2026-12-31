import { act, cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { useAuthStore } from '@/stores/authStore'
import { IndMoneyTokenGate } from './IndMoneyTokenGate'

afterEach(() => {
  cleanup()
  useAuthStore.getState().logout()
  vi.unstubAllGlobals()
})

it('checks the recorder only once the broker session is signed in', async () => {
  useAuthStore.getState().logout()
  const request = vi.fn(
    async (_url: RequestInfo | URL) =>
      new Response(JSON.stringify({ data: { status: 'expired_or_revoked' } }))
  )
  vi.stubGlobal('fetch', request)

  render(<IndMoneyTokenGate>OpenAlgo page</IndMoneyTokenGate>)
  expect(screen.getByText('OpenAlgo page')).toBeInTheDocument()
  expect(request).not.toHaveBeenCalled()

  act(() => useAuthStore.getState().login('test-user', 'indmoney'))
  expect(await screen.findByText('Refresh access token')).toBeInTheDocument()
  expect(request).toHaveBeenCalledOnce()
  expect(request.mock.calls[0]?.[0]).toMatch(/\/api\/broker\/indmoney-recorder-token$/)

  act(() => useAuthStore.getState().logout())
  await waitFor(() => expect(screen.getByText('OpenAlgo page')).toBeInTheDocument())
  expect(screen.queryByText('Refresh access token')).toBeNull()
  expect(request).toHaveBeenCalledOnce()
})
