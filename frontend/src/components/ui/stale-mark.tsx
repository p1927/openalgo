/** What a replayed price with the `stale` flag is (D671): shown and marks P&L, never fillable. */
export const STALE_TITLE = 'Old price: no recent trade, so no order fills on it'

/** The `*` beside every stale price on screen. Renders nothing for a current one. */
export function StaleMark({ stale }: { stale?: boolean }) {
  if (!stale) return null
  return (
    <span className="text-text-3" title={STALE_TITLE}>
      <span aria-hidden="true">*</span>
      <span className="sr-only"> old price</span>
    </span>
  )
}
