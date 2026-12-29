import { afterEach, describe, expect, it, vi } from 'vitest'
import { checkModeToggle } from './liveModeGuard'

describe('checkModeToggle', () => {
  afterEach(() => vi.restoreAllMocks())
  const noSync = async () => {}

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
      }
    )
    expect(reason).toBeTruthy()
  })
})
