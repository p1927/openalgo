import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, renderHook, waitFor } from '@testing-library/react'
import type { ReactNode } from 'react'
import { describe, expect, it, vi } from 'vitest'

vi.mock('@/api/agent', async (original) => ({
  ...(await original<typeof import('@/api/agent')>()),
  answerInboxItem: vi.fn().mockRejectedValue(new Error('Network Error')),
}))

import { useInbox } from '@/lib/agent/inbox'

describe('the inbox answer', () => {
  it('says the action may have run when the reply is lost', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { enabled: false } } })
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    )
    const { result } = renderHook(() => useInbox(), { wrapper })

    await act(async () => {
      result.current.answer({ id: 1 } as never, 'approve' as never)
    })

    await waitFor(() => expect(result.current.error).toMatch(/may have/i))
  })
})
