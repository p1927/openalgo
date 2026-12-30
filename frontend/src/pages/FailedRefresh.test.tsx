/**
 * A page must not report what did not happen (Latency's case is beside its page): a Refresh whose read failed says
 * nothing was refreshed, and an empty Holdings book does not ask a connected
 * user to connect a broker.
 */

import { fireEvent, screen, waitFor } from '@testing-library/react'
import type { ReactElement } from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { useAuthStore } from '@/stores/authStore'
import { renderWithQuery } from '@/test/queryRender'
import Holdings from './Holdings'
import Logs from './Logs'
import TrafficDashboard from './monitoring/TrafficDashboard'

const http = vi.hoisted(() => ({ get: vi.fn() }))
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }))

vi.mock('@/api/client', () => ({ webClient: { get: http.get } }))
vi.mock('@/utils/toast', () => ({ showToast: toast }))
vi.mock('@/api/trading', () => ({
  tradingApi: {
    getHoldings: vi.fn(async () => ({
      status: 'success',
      data: { holdings: [], statistics: null },
    })),
  },
}))

beforeEach(() => {
  http.get.mockReset()
  toast.success.mockReset()
  toast.error.mockReset()
})

const pages: [string, ReactElement][] = [
  ['Logs', <Logs key="logs" />],
  ['Traffic', <TrafficDashboard key="traffic" />],
]

describe('Refresh that fails', () => {
  it.each(pages)('%s does not claim success', async (_name, page) => {
    http.get.mockRejectedValue(new Error('down'))
    renderWithQuery(page)

    const button = await screen.findByRole('button', { name: /refresh/i })
    await waitFor(() => expect(button).toBeEnabled())
    const reads = http.get.mock.calls.length
    toast.error.mockReset()
    fireEvent.click(button)

    await waitFor(() => expect(http.get.mock.calls.length).toBeGreaterThan(reads))
    await waitFor(() => expect(toast.error).toHaveBeenCalled())
    await waitFor(() => expect(button).toBeEnabled())
    expect(toast.success).not.toHaveBeenCalled()
  })
})

describe('empty Holdings', () => {
  it('does not ask to connect a broker', async () => {
    useAuthStore.setState({ apiKey: 'key' })
    renderWithQuery(<Holdings />)

    expect(await screen.findByText('No holdings found')).toBeInTheDocument()
    expect(screen.queryByText(/connect a broker/i)).not.toBeInTheDocument()
  })
})
