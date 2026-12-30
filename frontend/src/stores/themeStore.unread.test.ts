import { renderHook } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { useModeName, useThemeStore } from './themeStore'

const reply = (status: number, body: unknown) =>
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => Response.json(body, { status }))
  )
const name = () => renderHook(() => useModeName()).result.current
const sync = () => useThemeStore.getState().syncAppMode()

afterEach(() => vi.unstubAllGlobals())

describe('the mode a badge names', () => {
  it.each([
    ['a server error', () => reply(500, {})],
    ['an error reply', () => reply(200, { status: 'error' })],
    [
      'no reply',
      () => vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('Failed to fetch'))),
    ],
  ])('is unknown, not Analyze, after %s', async (_case, fail) => {
    useThemeStore.setState({ appMode: 'analyzer' })
    fail()
    await sync()
    expect(name()).toBe('Unknown')
  })

  it.each([
    [true, 'Analyze'],
    [false, 'Live'],
  ])('is the server’s once it is read again (analyze %s)', async (analyze, shown) => {
    reply(500, {})
    await sync()
    reply(200, { status: 'success', data: { analyze_mode: analyze } })
    await sync()
    expect(name()).toBe(shown)
  })

  it('stays as it was for a signed-out reader', async () => {
    reply(200, { status: 'success', data: { analyze_mode: true } })
    await sync()
    reply(401, {})
    await sync()
    expect(name()).toBe('Analyze')
  })
})
