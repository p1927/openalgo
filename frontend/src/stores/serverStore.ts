import { useEffect, useRef } from 'react'
import { create } from 'zustand'

/**
 * The one record of "is OpenAlgo still answering?". `ServerConnection` keeps it; screens read it
 * instead of each keeping its own flag.
 */
export const useServerStore = create<{ lostSince: number | null; recoveries: number }>(() => ({
  /** Wall-clock of the first unanswered check; null while the server answers. */
  lostSince: null,
  /** Bumped each time a lost server answers again, so screens re-read at once. */
  recoveries: 0,
}))

export const useServerLost = () => useServerStore((s) => s.lostSince != null)

export const NOT_SENT = 'Not sent: OpenAlgo is not answering. Close and Cancel buttons still try.'

/**
 * For the sends that open or add to a position, or start or arm a strategy, never for one that closes,
 * cancels or stops: sent to a hung
 * server it could run long after, at a price the screen never showed.
 */
export function refuseWhileServerLost(): void {
  if (useServerStore.getState().lostSince == null) return
  // Shaped as a refusal, so every screen's own failure message says this sentence.
  throw Object.assign(new Error(NOT_SENT), {
    outcomeUnknown: false,
    response: { data: { message: NOT_SENT } },
  })
}

/** Run `reload` when the server answers again. */
export function useOnServerRecovered(reload: () => void, enabled = true): void {
  const recoveries = useServerStore((s) => s.recoveries)
  const latest = useRef(reload)
  latest.current = reload
  const seen = useRef(recoveries)
  useEffect(() => {
    if (recoveries === seen.current) return
    seen.current = recoveries
    if (enabled) latest.current()
  }, [recoveries, enabled])
}
