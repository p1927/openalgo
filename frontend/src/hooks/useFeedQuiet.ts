import { useEffect, useReducer } from 'react'
import type { SymbolData } from '@/lib/MarketDataManager'

/** A feed with no price for this long is not live, however open its socket is. */
export const FEED_QUIET_MS = 30_000

/** True when none of these symbols has had a price for `FEED_QUIET_MS`, or ever. */
export function useFeedQuiet(data: ReadonlyMap<string, SymbolData>): boolean {
  let newest = 0
  for (const entry of data.values()) newest = Math.max(newest, entry.lastUpdate ?? 0)
  const [, lookAgain] = useReducer((n: number) => n + 1, 0)
  // Nothing arrives to redraw the screen when a feed goes silent, so look when it would turn quiet.
  useEffect(() => {
    const left = newest + FEED_QUIET_MS - Date.now()
    if (!newest || left <= 0) return
    const timer = setTimeout(lookAgain, Math.min(left, FEED_QUIET_MS) + 1)
    return () => clearTimeout(timer)
  }, [newest])
  return Date.now() - newest >= FEED_QUIET_MS
}
