import { create } from 'zustand'
import { persist } from 'zustand/middleware'
import { API_BASE_URL } from '@/api/basePath'
import { checkModeToggle } from '@/lib/liveModeGuard'
import { showToast } from '@/utils/toast'

export type ThemeMode = 'light' | 'dark'
export type AppMode = 'live' | 'analyzer'
/** The Live accent. Green, blue and orange are not offered: they mean profit, buy and sell. */
export type ThemeColor = 'magenta' | 'violet' | 'ink'
/** Where the app's navigation sits: the side rail, or the classic top bar. */
export type NavStyle = 'rail' | 'top'

const NEUTRAL_ACCENTS = new Set(['zinc', 'slate', 'gray', 'neutral', 'stone', 'ink'])

/**
 * An accent saved from the earlier eight swatches, mapped to the three offered
 * now: violet stays Violet, the greys become Ink, and every other value,
 * including an unreadable one, becomes the default Magenta.
 */
export function migrateAccent(saved: unknown): ThemeColor {
  if (saved === 'violet') return 'violet'
  if (typeof saved === 'string' && NEUTRAL_ACCENTS.has(saved)) return 'ink'
  return 'magenta'
}

/** Brings a theme saved by an earlier version to this one, keeping every other field. */
export function migrateThemeState(persisted: unknown, _version: number): unknown {
  const saved = (persisted ?? {}) as Record<string, unknown>
  return {
    ...saved,
    color: migrateAccent(saved.color),
    nav: saved.nav === 'top' ? 'top' : 'rail',
  }
}

// Event emitter for mode changes
type ModeChangeCallback = (newMode: AppMode) => void
const modeChangeListeners: Set<ModeChangeCallback> = new Set()

export const onModeChange = (callback: ModeChangeCallback): (() => void) => {
  modeChangeListeners.add(callback)
  return () => {
    modeChangeListeners.delete(callback)
  }
}

const notifyModeChange = (newMode: AppMode) => {
  modeChangeListeners.forEach((cb) => cb(newMode))
}

interface ThemeStore {
  mode: ThemeMode
  color: ThemeColor
  appMode: AppMode
  nav: NavStyle
  /**
   * The side rail folded (false) or open (true), as the trader last left it.
   * Null until they press its toggle, so the rail follows the screen width.
   */
  railExpanded: boolean | null
  isTogglingMode: boolean
  /** The last read of the mode failed, so `appMode` is only what was last seen. */
  modeUnread: boolean

  setMode: (mode: ThemeMode) => void
  setColor: (color: ThemeColor) => void
  setNav: (nav: NavStyle) => void
  setRailExpanded: (expanded: boolean) => void
  setAppMode: (appMode: AppMode) => void
  toggleMode: () => void
  toggleAppMode: () => Promise<{ success: boolean; message?: string }>
  syncAppMode: () => Promise<boolean>
}

export const useThemeStore = create<ThemeStore>()(
  persist(
    (set, get) => ({
      mode: 'light',
      color: 'magenta',
      appMode: 'analyzer',
      nav: 'rail',
      railExpanded: null,
      isTogglingMode: false,
      modeUnread: false,

      setMode: (mode) => {
        // Only allow theme change in live mode
        if (get().appMode !== 'live') return

        set({ mode })
        if (typeof document !== 'undefined') {
          document.documentElement.classList.toggle('dark', mode === 'dark')
        }
      },

      setColor: (color) => {
        // Only allow color change in live mode
        if (get().appMode !== 'live') return

        set({ color })
        if (typeof document !== 'undefined') {
          document.documentElement.setAttribute('data-theme', color)
        }
      },

      // Where the navigation sits is layout, not colour, so Analyze mode allows it.
      setNav: (nav) => set({ nav }),

      // Kept here rather than in the frame, because the frame is drawn anew on
      // every reload and by each page that draws its own (the agent, Historify
      // charts), so a fold kept in the frame would be lost each time.
      setRailExpanded: (railExpanded) => set({ railExpanded }),

      setAppMode: (appMode) => {
        const previousMode = get().appMode
        set({ appMode, modeUnread: false })
        if (typeof document !== 'undefined') {
          // Remove all mode classes first
          document.documentElement.classList.remove('analyzer', 'sandbox', 'dark')

          if (appMode === 'live') {
            // Restore the saved light/dark mode when returning to live
            const savedMode = get().mode
            document.documentElement.classList.toggle('dark', savedMode === 'dark')
          } else {
            // Analyzer has its own look, a petrol ground with a cyan accent,
            // whatever light or dark the trader saved.
            document.documentElement.classList.add('analyzer')
          }
        }
        // Notify listeners if mode changed
        if (previousMode !== appMode) {
          notifyModeChange(appMode)
        }
      },

      toggleMode: () => {
        // Only allow toggle in live mode
        if (get().appMode !== 'live') return

        const newMode = get().mode === 'light' ? 'dark' : 'light'
        set({ mode: newMode })
        if (typeof document !== 'undefined') {
          document.documentElement.classList.toggle('dark', newMode === 'dark')
        }
      },

      // Toggle app mode via backend API
      toggleAppMode: async (): Promise<{ success: boolean; message?: string }> => {
        if (get().isTogglingMode) return { success: false, message: 'Already toggling' }

        set({ isTogglingMode: true })
        // Once the switch is sent, a failure does not mean it was not applied: ask the server.
        let sent = false
        const unconfirmed = async (message: string) => {
          if (!sent || (await get().syncAppMode())) return { success: false, message }
          return {
            success: false,
            message: 'The mode could not be confirmed. Reload before placing orders.',
          }
        }
        try {
          const blocked = await checkModeToggle(() => get().appMode, get().syncAppMode)
          if (blocked) return { success: false, message: blocked }

          // First fetch CSRF token
          const csrfResponse = await fetch(`${API_BASE_URL}/auth/csrf-token`, {
            credentials: 'include',
          })
          // Without a token the switch would be refused for a reason the
          // trader cannot see, so stop here with one they can act on.
          if (!csrfResponse.ok) {
            return {
              success: false,
              message: 'Could not switch mode. Refresh the page and try again.',
            }
          }
          const csrfData = await csrfResponse.json()

          sent = true
          const response = await fetch(`${API_BASE_URL}/auth/analyzer-toggle`, {
            method: 'POST',
            credentials: 'include',
            headers: {
              'Content-Type': 'application/json',
              'X-CSRFToken': csrfData.csrf_token,
            },
          })

          const data = await response.json()

          if (response.ok && data.status === 'success') {
            const newMode: AppMode = data.data.analyze_mode ? 'analyzer' : 'live'
            get().setAppMode(newMode)
            // Live positions left open in Analyze: stays until closed.
            if (data.data.warning) {
              showToast.warning(data.data.warning, undefined, { duration: Infinity })
            }
            return { success: true, message: data.data.message }
          } else {
            return unconfirmed(data.message || 'Failed to toggle mode')
          }
        } catch (_error) {
          return unconfirmed('Network error')
        } finally {
          set({ isTogglingMode: false })
        }
      },

      // Sync app mode from backend
      syncAppMode: async () => {
        try {
          const response = await fetch(`${API_BASE_URL}/auth/analyzer-mode`, {
            credentials: 'include',
          })

          if (response.ok) {
            const data = await response.json()
            if (data.status === 'success') {
              const backendMode: AppMode = data.data.analyze_mode ? 'analyzer' : 'live'
              const currentMode = get().appMode
              if (currentMode !== backendMode) {
                get().setAppMode(backendMode)
              }
              set({ modeUnread: false })
              return true
            }
            // If backend returns error status but response.ok, keep current appMode
          }
          // If request fails (401, etc.) - user is logged out, keep current appMode
          // This preserves the theme across logout for visual continuity
          // A signed-out reader has no mode to be wrong about; any other failure leaves it unknown.
          if (response.status !== 401) set({ modeUnread: true })
        } catch (_error) {
          // On error, keep current appMode - preserves theme across logout
          set({ modeUnread: true })
        }
        return false
      },
    }),
    {
      name: 'openalgo-theme',
      version: 1,
      migrate: migrateThemeState,
      partialize: (state) => ({
        mode: state.mode,
        color: state.color,
        appMode: state.appMode, // Persist appMode for visual continuity across logout
        nav: state.nav,
        railExpanded: state.railExpanded,
      }),
      onRehydrateStorage: () => (state) => {
        // Apply theme on rehydration
        if (state && typeof document !== 'undefined') {
          document.documentElement.classList.remove('analyzer', 'sandbox', 'dark')

          // Apply persisted appMode for visual continuity
          if (state.appMode === 'analyzer') {
            document.documentElement.classList.add('analyzer')
          } else {
            // Live mode - apply light/dark preference
            document.documentElement.classList.toggle('dark', state.mode === 'dark')
          }
          document.documentElement.setAttribute('data-theme', state.color)
        }
      },
    }
  )
)

/** The mode as a badge names it: a mode that could not be read is never shown as Analyze. */
export const useModeName = (): 'Live' | 'Analyze' | 'Unknown' =>
  useThemeStore((state) =>
    state.modeUnread ? 'Unknown' : state.appMode === 'live' ? 'Live' : 'Analyze'
  )

// The mode can change from the API or another tab: re-read it when this tab regains focus.
if (typeof window !== 'undefined') {
  window.addEventListener('focus', () => void useThemeStore.getState().syncAppMode())
}
