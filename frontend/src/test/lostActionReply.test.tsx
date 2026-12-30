/**
 * A write whose reply is lost may have been applied: no screen may call it failed.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'

const rest = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), info: vi.fn() }))

vi.mock('@/api/client', () => ({
  webClient: { get: rest.get, post: rest.post },
  apiClient: { get: vi.fn(), post: vi.fn() },
  authClient: { post: vi.fn() },
  fetchCSRFToken: vi.fn(async () => 'csrf'),
  API_BASE_URL: '',
  default: { get: vi.fn(), post: vi.fn() },
}))
vi.mock('@/utils/toast', () => ({ showToast: toast }))

import { closeStrategy, startStrategy } from '@/api/openscriptRunner'
import { type AgentFrame, streamAgentFrames } from '@/lib/agent/stream'

beforeEach(() => vi.clearAllMocks())

describe('deployment start and close', () => {
  it('says the outcome is unknown when no reply came', async () => {
    rest.post.mockRejectedValue(new Error('Network Error'))
    await expect(startStrategy('x.oscript')).rejects.toThrow('No clear answer')
    await expect(closeStrategy('x.oscript')).rejects.toThrow('No clear answer')
  })

  it('still shows a refusal in the server words', async () => {
    rest.post.mockRejectedValue({ response: { status: 409, data: { message: 'No settings' } } })
    await expect(startStrategy('x.oscript')).rejects.toThrow('No settings')
  })
})

describe('agent approval stream', () => {
  it('says an approved action may have run when the confirm reply is lost', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('Failed to fetch')))
    const frames: AgentFrame[] = []
    await streamAgentFrames({ path: '/chat/confirm', body: {}, onFrame: (f) => frames.push(f) })
    expect(JSON.stringify(frames)).toContain('may have run')
    vi.unstubAllGlobals()
  })
})
