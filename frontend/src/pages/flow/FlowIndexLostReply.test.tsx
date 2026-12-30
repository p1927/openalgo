import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import * as flow from '@/api/flow'
import { render, screen, waitFor } from '@/test/test-utils'
import FlowIndex from './FlowIndex'

const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), info: vi.fn() }))
vi.mock('@/utils/toast', () => ({ showToast: toast }))
vi.mock('@/api/flow', async () => ({
  ...(await vi.importActual<typeof import('@/api/flow')>('@/api/flow')),
  listWorkflows: vi.fn(),
  activateWorkflow: vi.fn(),
}))

describe('Flow list, lost reply', () => {
  beforeEach(() => vi.clearAllMocks())

  it('does not show a bare transport error, and re-reads the list', async () => {
    vi.mocked(flow.listWorkflows).mockResolvedValue([
      { id: 1, name: 'Breakout', is_active: false, webhook_enabled: false } as never,
    ])
    vi.mocked(flow.activateWorkflow).mockRejectedValue(new Error('Network Error'))
    render(
      <QueryClientProvider client={new QueryClient()}>
        <FlowIndex />
      </QueryClientProvider>
    )
    await userEvent.click(await screen.findByRole('button', { name: 'Workflow actions' }))
    await userEvent.click(await screen.findByRole('menuitem', { name: 'Activate' }))
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(expect.stringContaining('No clear answer'), 'flow')
    )
    await waitFor(() => expect(flow.listWorkflows).toHaveBeenCalledTimes(2))
  })
})
