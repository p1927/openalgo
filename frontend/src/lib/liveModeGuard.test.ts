import { afterEach, describe, expect, it, vi } from 'vitest'
import { checkModeToggle } from './liveModeGuard'

describe('checkModeToggle', () => {
  afterEach(() => vi.restoreAllMocks())
  const noSync = async () => true

  it('blocks going live when the user declines', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(false)
    expect(await checkModeToggle(() => 'analyzer', noSync)).toBeTruthy()
  })

  it('allows going live when confirmed, and leaving live without asking', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
    expect(await checkModeToggle(() => 'analyzer', noSync)).toBeNull()
    expect(await checkModeToggle(() => 'live', noSync)).toBeNull()
    expect(confirm).toHaveBeenCalledTimes(1)
  })

  it('stops when the badge was stale', async () => {
    let mode: 'live' | 'analyzer' = 'live'
    const reason = await checkModeToggle(
      () => mode,
      async () => {
        mode = 'analyzer'
        return true
      }
    )
    expect(reason).toBeTruthy()
  })

  it('switches nothing when the server mode cannot be read', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
    expect(await checkModeToggle(() => 'live', async () => false)).toBeTruthy()
    expect(confirm).not.toHaveBeenCalled()
  })
})
