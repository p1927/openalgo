/**
 * The server's sentence for a failed request, whatever its status (such as "log in again"), or the
 * fallback when a broker's web page or an object came in its place. `serverSentence` passes on a 409
 * or 429 only, and the advice to check the order book before closing again comes with a 5xx.
 */
export function serverMessage(error: unknown, fallback: string): string {
  const { response } = error as { response?: { data?: { message?: unknown } } }
  const said = response?.data?.message
  if (typeof said !== 'string' || said.length > 400 || /<\/?[a-z!]/i.test(said)) return fallback
  return said.trim() || fallback
}
