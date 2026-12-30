/**
 * What stands behind a win rate: one day's trades saw one market, so the sample is the days they closed on, with the
 * 95% Wilson interval on that many (the same rule as the server's `_win_rate_evidence`).
 */
export function winRateRange(
  winRate: number,
  closedAt: string[]
): { days: number; low: number; high: number } | null {
  const days = new Set(closedAt.map((stamp) => stamp.slice(0, 10))).size
  if (days === 0) return null
  const z = 1.96
  const centre = winRate + (z * z) / (2 * days)
  const margin = z * Math.sqrt((winRate * (1 - winRate)) / days + (z * z) / (4 * days * days))
  const scale = 1 + (z * z) / days
  return {
    days,
    low: Math.max(0, (centre - margin) / scale),
    high: Math.min(1, (centre + margin) / scale),
  }
}

/** "3 days, 95% range 21%–94%, breaks even at 75%"; "" for what is unknown. */
export function winRateText(
  days: number | null | undefined,
  low: number | null | undefined,
  high: number | null | undefined,
  breakeven: number | null | undefined
): string {
  const pct = (value: number) => `${Math.round(value * 100)}%`
  return [
    days == null ? '' : `${days} ${days === 1 ? 'day' : 'days'} of trades`,
    low == null || high == null ? '' : `95% range ${pct(low)}–${pct(high)}`,
    breakeven == null ? '' : `breaks even at ${pct(breakeven)}`,
  ]
    .filter(Boolean)
    .join(', ')
}
