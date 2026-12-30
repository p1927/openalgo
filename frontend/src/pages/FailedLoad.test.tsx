import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useThemeStore } from '@/stores/themeStore'
import { render, screen, waitFor } from '@/test/test-utils'
import ApiKey from './ApiKey'
import ProfilePage from './Profile'
import TelegramConfig from './telegram/TelegramConfig'
import WhatsAppIndex from './whatsapp/WhatsAppIndex'

// A screen that could not read the server must not show defaults as the saved values,
// and a write whose reply was lost must not leave the old mode on screen.

const get = vi.fn()

vi.mock('@/api/client', () => ({
  webClient: { get: (...args: unknown[]) => get(...args), post: vi.fn() },
  fetchCSRFToken: async () => 'csrf-123',
}))
vi.mock('@/components/socket/SocketProvider', () => ({
  useSocketContext: () => ({ socket: null }),
}))

const json = (payload: unknown, status = 200) =>
  new Response(JSON.stringify(payload), {
    status,
    headers: { 'content-type': 'application/json' },
  })

beforeEach(() => {
  get.mockReset()
  get.mockRejectedValue(new Error('500'))
})
afterEach(() => {
  vi.unstubAllGlobals()
  window.history.pushState({}, '', '/')
})

describe('API Key page', () => {
  it('offers no new key and no order mode when the read failed', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => json({ status: 'error', message: 'locked' }, 500))
    )
    render(<ApiKey />)
    expect(await screen.findByRole('button', { name: 'Retry' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Generate' })).toBeNull()
    expect(screen.queryByText(/execute immediately/i)).toBeNull()
  })

  it('shows an order mode the server could not read as unknown', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => json({ api_key: 'a'.repeat(64), order_mode: null }))
    )
    render(<ApiKey />)
    expect(await screen.findByText(/the order mode could not be read/)).toBeInTheDocument()
    expect(screen.queryByText(/execute immediately$/i)).toBeInTheDocument() // the button caption only
    expect(screen.queryByText(/All orders will execute/)).toBeNull()
  })

  it('re-reads the mode when the reply to a change is lost', async () => {
    let mode = 'auto'
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        if (url === '/apikey/mode') {
          mode = 'semi_auto'
          throw new TypeError('socket closed')
        }
        return json({ api_key: 'a'.repeat(64), order_mode: mode })
      })
    )
    render(<ApiKey />)
    await userEvent.click(await screen.findByRole('button', { name: 'Semi-Auto' }))
    expect(await screen.findByText(/All orders will be queued/)).toBeInTheDocument()
  })
})

describe('the Live and Analyze switch', () => {
  it('takes the mode from the server when the reply to the switch is lost', async () => {
    useThemeStore.setState({ appMode: 'analyzer', isTogglingMode: false })
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    let live = false
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        if (url.endsWith('/auth/csrf-token')) return json({ csrf_token: 'tok' })
        if (url.endsWith('/auth/analyzer-toggle')) {
          live = true
          throw new TypeError('socket closed')
        }
        return json({ status: 'success', data: { analyze_mode: !live } })
      })
    )
    const result = await useThemeStore.getState().toggleAppMode()
    expect(result.success).toBe(false)
    expect(useThemeStore.getState().appMode).toBe('live')
  })
})

describe('settings forms whose load failed', () => {
  it.each([
    ['smtp', /save smtp settings/i],
    ['broker', /save ngrok settings/i],
  ])('Profile %s cannot be saved', async (tab, button) => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => json({}, 404))
    )
    window.history.pushState({}, '', `/profile?tab=${tab}`)
    render(<ProfilePage />)
    expect(await screen.findByRole('button', { name: button })).toBeDisabled()
  })

  it('Telegram configuration cannot be saved', async () => {
    render(<TelegramConfig />)
    expect(await screen.findByRole('button', { name: /save configuration/i })).toBeDisabled()
  })

  it('WhatsApp does not claim the phone is unpaired', async () => {
    render(<WhatsAppIndex />)
    expect(await screen.findByRole('button', { name: 'Retry' })).toBeInTheDocument()
    await waitFor(() => expect(screen.queryByText('No device linked yet')).toBeNull())
  })
})

// A password manager fills `current-password`, `off` and unmarked password boxes with the
// OpenAlgo login, which Save would then send on to the mail server or Telegram.
describe('third-party secret fields', () => {
  it.each([
    ['SMTP password', '/profile?tab=smtp', ProfilePage, /app password/i],
    ['Telegram token', '/', TelegramConfig, /bot token$/i],
  ])('%s is not filled with a saved login', async (_name, path, Page, placeholder) => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => json({}, 404))
    )
    window.history.pushState({}, '', path)
    render(<Page />)
    expect(await screen.findByPlaceholderText(placeholder)).toHaveAttribute(
      'autocomplete',
      'new-password'
    )
  })
})
