import { useCallback, useRef, useState } from 'react'

/**
 * Which rows have a request without a reply yet. Each row has its own entry, so
 * pressing another row never gives the first its button back, and a second press
 * on a row already sending does nothing.
 *
 * `begin` answers false when the row is already sending: the caller stops there.
 * Every `begin` that answered true is followed by one `end`, reply or failure.
 */
export function usePendingIds<K extends string | number>() {
  const inFlight = useRef(new Set<K>())
  const [pending, setPending] = useState<ReadonlySet<K>>(new Set())

  const begin = useCallback((id: K): boolean => {
    if (inFlight.current.has(id)) return false
    inFlight.current.add(id)
    setPending(new Set(inFlight.current))
    return true
  }, [])

  const end = useCallback((id: K) => {
    inFlight.current.delete(id)
    setPending(new Set(inFlight.current))
  }, [])

  return { pending, begin, end }
}
