/**
 * One `idempotency_key` per order intent. The server places a key's order once and answers a repeat
 * with the first reply, so a send that got no clear answer must go again under the same key. Every
 * other send gets a new key, so an intentional repeat of an identical order is never held back.
 *
 * ponytail: the unanswered keys live in this tab's memory, so a reload after a lost reply forgets them.
 */
import { webClient } from '@/api/client'
import { useThemeStore } from '@/stores/themeStore'
import { showToast } from '@/utils/toast'

/** How long after a send with no clear answer an identical one counts as its retry. */
export const RETRY_WINDOW_MS = 5 * 60_000

export const ALREADY_SENT =
  'This was already sent, so it was not sent again. Check the order book before sending another.'

const unanswered = new Map<string, { key: string; until: number }>()

/** `crypto.randomUUID` needs a secure context, and OpenAlgo is often served over plain http. */
const newKey = (): string =>
  Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) =>
    b.toString(16).padStart(2, '0')
  ).join('')

/** The mode the screen shows, as a session route reads it: it refuses (409) when in the other. */
export const screenMode = (): 'live' | 'sandbox' =>
  useThemeStore.getState().appMode === 'analyzer' ? 'sandbox' : 'live'

/** After such a refusal the badge is stale: read the server's mode again. */
export function syncIfModeChanged(err: unknown): void {
  const reply = err as { response?: { status?: number; data?: { code?: string } } } | null
  if (reply?.response?.status === 409 && reply.response.data?.code === 'mode_changed') {
    void useThemeStore.getState().syncAppMode()
  }
}

/** What identifies an intent: the request without the live price the scalping page adds. */
export const intentOf = (path: string, body: object): string =>
  path + JSON.stringify({ ...body, ltp: undefined })

/** A reply that does not say whether the order (or one of its legs) reached the broker. */
export function unclearReply(body: unknown): boolean {
  const results = (body as { results?: unknown } | null | undefined)?.results
  return Array.isArray(results) && results.some((leg) => leg?.outcome_unknown)
}

/** An axios error with no reply, or one that leaves the order's fate open. */
export function unclearError(err: unknown): boolean {
  const status = (err as { response?: { status?: number } } | null)?.response?.status
  return status === undefined || status >= 500 || status === 408
}

export function sayIfReplayed(body: unknown): void {
  if ((body as { replayed?: boolean } | null | undefined)?.replayed) showToast.info(ALREADY_SENT)
}

/**
 * Send under this intent's key, keeping the key for the retry when the outcome stayed unknown.
 * Taking the key removes it, so two sends running at once never share one.
 */
export async function sendKeyed<T>(
  intent: string,
  send: (key: string) => Promise<T>,
  replyUnclear: (reply: T) => boolean | Promise<boolean>,
  errorUnclear: (err: unknown) => boolean = unclearError
): Promise<T> {
  const held = unanswered.get(intent)
  unanswered.delete(intent)
  const key = held && held.until > Date.now() ? held.key : newKey()
  const keep = () => unanswered.set(intent, { key, until: Date.now() + RETRY_WINDOW_MS })
  let reply: T
  try {
    reply = await send(key)
  } catch (err) {
    if (errorUnclear(err)) keep()
    throw err
  }
  if (await replyUnclear(reply)) keep()
  return reply
}

/**
 * Whether an exit, cancel or change got no answer to read. One the server wrote, a stored one sent
 * back included, was read: the next press is a new request, so a failed exit can be sent again.
 */
function unansweredExit(err: unknown): boolean {
  const reply = (
    err as {
      response?: {
        status: number
        data?: { status?: string; replayed?: boolean; outcome_unknown?: boolean }
      }
    } | null
  )?.response
  if (!reply || reply.status === 408) return true
  if (reply.data?.replayed) return false
  return !!reply.data?.outcome_unknown || (reply.status >= 500 && !reply.data?.status)
}

/** The one send of an exit, a cancel or a change from the web screens, under its intent's key. */
export async function postKeyed<T>(path: string, body: object): Promise<T> {
  // A body that names a book's mode keeps it; any other says what the screen shows.
  const named = (body as { mode?: string }).mode
  const sent = { ...body, mode: named ?? screenMode() }
  try {
    const response = await sendKeyed(
      intentOf(path, sent),
      (key) => webClient.post<T>(path, { ...sent, idempotency_key: key }),
      () => false,
      unansweredExit
    )
    sayIfReplayed(response.data)
    return response.data
  } catch (err) {
    syncIfModeChanged(err)
    sayIfReplayed((err as { response?: { data?: unknown } } | null)?.response?.data)
    throw err
  }
}
