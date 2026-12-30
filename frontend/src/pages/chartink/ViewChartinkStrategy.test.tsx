import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { chartinkApi } from '@/api/chartink'
import { render, screen, waitFor } from '@/test/test-utils'
import ViewChartinkStrategy from './ViewChartinkStrategy'

const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), info: vi.fn() }))
vi.mock('@/utils/toast', () => ({ showToast: toast }))
vi.mock('react-router', async () => ({
  ...(await vi.importActual<typeof import('react-router')>('react-router')),
  useParams: () => ({ strategyId: '3' }),
}))
vi.mock('@/api/chartink', () => ({
  chartinkApi: { getStrategy: vi.fn(), toggleStrategy: vi.fn(), deleteStrategy: vi.fn() },
}))

const answer = (is_active: boolean) =>
  ({
    strategy: { id: 3, name: 'Scan', is_active, is_intraday: false, webhook_id: 'w' },
    mappings: [],
  }) as never

describe('Chartink toggle, lost reply', () => {
  beforeEach(() => vi.clearAllMocks())

  it('shows the state the server holds, so a second press cannot flip it back blind', async () => {
    vi.mocked(chartinkApi.getStrategy)
      .mockResolvedValueOnce(answer(true))
      .mockResolvedValue(answer(false))
    vi.mocked(chartinkApi.toggleStrategy).mockRejectedValue(new Error('Network Error'))
    render(<ViewChartinkStrategy />)
    await userEvent.click(await screen.findByRole('button', { name: 'Deactivate' }))
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Activate' })).toBeInTheDocument()
    )
    expect(toast.error).toHaveBeenCalledWith(expect.stringContaining('No clear answer'), 'chartink')
  })
})
