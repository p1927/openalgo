import type { AppMode } from '@/stores/themeStore'

/**
 * Gate for the analyze/live toggle. Re-reads the server's mode first, so a stale badge can
 * never turn "go to analyze" into an unconfirmed "go live".
 * Returns null to proceed, or the reason to stay put.
 */
export async function checkModeToggle(
  getMode: () => AppMode,
  syncMode: () => Promise<boolean>
): Promise<string | null> {
  const shown = getMode()
  // An unread server mode proves nothing about the badge: a blind toggle could go live unasked.
  if (!(await syncMode())) return 'Could not read the current mode from the server. Nothing was switched.'
  if (getMode() !== shown) return 'Mode had already changed on the server. Check the badge.'
  if (shown === 'live') return null
  return window.confirm('Switch to LIVE mode? Orders will reach your broker with real money.')
    ? null
    : 'Stayed in Analyze mode'
}
