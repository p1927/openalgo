import type { StartedRun } from '@/api/strategy_module'

/** What to warn about after a start, or null when every leg was accepted. */
export function startProblem(legs: StartedRun['legs']): string | null {
  const failed = legs.filter((leg) => leg.ok === false || leg.status === 'rejected')
  // A lost reply or a leg that was never sent is not a rejection: "rejected" invites
  // placing it by hand, and holding it twice.
  const unknown = failed.filter((leg) => leg.unknown).length
  const notSent = failed.filter((leg) => !leg.unknown && leg.error?.startsWith('Not sent')).length
  const rejected = failed.length - unknown - notSent
  const parts = [
    unknown &&
      `${unknown} leg(s) got no reply and may be at the broker. Check the order book before placing anything`,
    rejected && `${rejected} leg(s) were rejected. See the Orders tab`,
    notSent && `${notSent} leg(s) were not sent. See the Events tab`,
  ].filter(Boolean)
  return parts.length ? `Run started, but ${parts.join('. ')}.` : null
}
