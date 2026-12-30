import type { Page } from '@playwright/test'
import { describe, expect, it, vi } from 'vitest'
import { ensureAuthenticated } from '../../e2e/fixtures/live-backend-auth'

// Journey J-UOA-005: the live-stack specs place orders, so the login they share must refuse to go on
// against any broker but the order-less simulator.

function pageConnectedTo(brokerName: string | undefined): Page {
  const field = {
    waitFor: vi.fn(),
    fill: vi.fn(),
    click: vi.fn(),
    count: vi.fn(async () => 0),
    first: () => field,
    nth: () => field,
  }
  const answers: Record<string, unknown> = {
    '/auth/check-setup': { needs_setup: false },
    '/api/broker/capabilities': { data: { broker_name: brokerName } },
  }
  return {
    request: { get: vi.fn(async (url: string) => ({ json: async () => answers[url] })) },
    goto: vi.fn(),
    locator: () => field,
    getByRole: () => field,
    waitForLoadState: vi.fn(),
    waitForURL: vi.fn(),
    url: () => 'http://scratch/dashboard',
  } as unknown as Page
}

describe('live e2e login', () => {
  it.each([
    'zerodha',
    'indmoney',
    undefined,
  ])('refuses when the connected broker is %s', async (name) => {
    await expect(ensureAuthenticated(pageConnectedTo(name))).rejects.toThrow('live e2e refused')
  })

  it('goes on against the simulator', async () => {
    await expect(ensureAuthenticated(pageConnectedTo('stock_simulator'))).resolves.toBeUndefined()
  })
})
