/**
 * Where the OpenAlgo server is, for every root-absolute URL: `VITE_API_URL`, or the base
 * path the app is built under (`/apps/openalgo/` behind the gateway, empty otherwise).
 * A leaf module, so a test that mocks `@/api/client` still gets the real value.
 */
export const API_BASE_URL =
  import.meta.env.VITE_API_URL || import.meta.env.BASE_URL.replace(/\/$/, '')

/** A root-absolute path from the server, under that base path. */
export function withBasePath(url: string): string {
  const rooted = url.startsWith('/') && !url.startsWith('//')
  return rooted && !url.startsWith(`${API_BASE_URL}/`) ? `${API_BASE_URL}${url}` : url
}
