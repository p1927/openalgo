import type { OpenInterestUnit } from '@/types/option-chain'

/** Open interest in whole lots, from the figure as the exchange publishes it; unknown stays null. */
export function openInterestInLots(
  oi: number | null,
  lotSize: number | undefined,
  unit: OpenInterestUnit | null | undefined
): number | null {
  if (oi === null) return null
  return Math.round(unit === 'lots' ? oi : oi / (lotSize || 1))
}

/**
 * A sum of open interest figures, null when any of them is unknown: a partial
 * sum is not the open interest (the server's `side_oi`).
 */
export function totalOi(values: (number | null | undefined)[]): number | null {
  let total = 0
  for (const value of values) {
    if (typeof value !== 'number' || !Number.isFinite(value)) return null
    total += value
  }
  return total
}

/** One side of a chain: the contracts it lists, 0 when it lists none. */
export function sideOi(legs: ({ oi: number | null } | null | undefined)[]): number | null {
  return totalOi(legs.filter((leg) => !!leg).map((leg) => leg.oi))
}
