import { AlertTriangle } from 'lucide-react'
import { useEffect } from 'react'
import { API_BASE_URL } from '@/api/basePath'
import { useServerStore } from '@/stores/serverStore'

export const CHECK_EVERY_MS = 10_000
export const CHECK_TIMEOUT_MS = 8_000

/** Any health verdict is an answer, "fail" (503) included: no reply, or a proxy's error page, is not. */
async function serverAnswers(): Promise<boolean> {
  const abort = new AbortController()
  const timer = setTimeout(() => abort.abort(), CHECK_TIMEOUT_MS)
  try {
    const response = await fetch(`${API_BASE_URL}/health/status`, {
      cache: 'no-store',
      signal: abort.signal,
    })
    const status = (await response.json())?.status
    return status === 'pass' || status === 'warn' || status === 'fail'
  } catch {
    return false
  } finally {
    clearTimeout(timer)
  }
}

/** Checks that the server answers, and says on screen when it does not. Mounted once per frame. */
export function ServerConnection() {
  const lostSince = useServerStore((s) => s.lostSince)

  useEffect(() => {
    let stopped = false
    let timer: ReturnType<typeof setTimeout>
    // One check at a time: the next is set only after this one has settled.
    const check = async () => {
      const answered = await serverAnswers()
      if (stopped) return
      const { lostSince: since, recoveries } = useServerStore.getState()
      if (!answered && since == null) useServerStore.setState({ lostSince: Date.now() })
      if (answered && since != null)
        useServerStore.setState({ lostSince: null, recoveries: recoveries + 1 })
      timer = setTimeout(check, CHECK_EVERY_MS)
    }
    void check()
    return () => {
      stopped = true
      clearTimeout(timer)
    }
  }, [])

  // index.css takes the profit and loss colours off every figure while this is set.
  useEffect(() => {
    document.documentElement.toggleAttribute('data-server-lost', lostSince != null)
    return () => document.documentElement.removeAttribute('data-server-lost')
  }, [lostSince])

  if (lostSince == null) return null
  return (
    <div
      role="alert"
      // Near the bottom: across the top it hid the chart toolbar and its feed dot.
      className="pointer-events-none fixed inset-x-2 bottom-20 z-[100] mx-auto flex w-fit max-w-[calc(100%-1rem)] items-center gap-2 rounded-md bg-warning px-3 py-1.5 text-center text-sm font-medium text-black shadow-lg md:bottom-10"
    >
      <AlertTriangle aria-hidden="true" className="size-4 shrink-0" />
      <span>
        OpenAlgo has not answered since {new Date(lostSince).toLocaleTimeString()}. Figures on
        screen are old. New orders are not sent; Close and Cancel still try, so check your broker.
      </span>
    </div>
  )
}
