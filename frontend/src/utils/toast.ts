/**
 * Toast utility with alert category support
 *
 * This utility wraps the sonner toast library to provide category-based
 * toast filtering. Toasts are only shown if:
 * 1. Master toasts toggle is enabled
 * 2. The specific category is enabled (if category is specified)
 *
 * Usage:
 * import { showToast } from '@/utils/toast'
 *
 * // With category (respects user settings)
 * showToast.success('Order placed', 'orders')
 * showToast.error('Failed to save', 'flow')
 *
 * // Without category (always shows if master toggle enabled)
 * showToast.success('Copied to clipboard')
 *
 * // For validation errors (should always show - don't use category)
 * showToast.error('Please fill all required fields')
 */

import { toast } from 'sonner'
import { type AlertCategories, useAlertStore } from '@/stores/alertStore'

type ToastType = 'success' | 'error' | 'warning' | 'info'

interface ToastOptions {
  duration?: number
  description?: string
  /** A toast with the id of one already shown replaces it. */
  id?: string
}

/**
 * Show a toast notification respecting alert settings
 * @param type - Toast type (success, error, warning, info)
 * @param message - Toast message
 * @param category - Optional category for filtering
 * @param options - Optional toast options
 */
const show = (
  type: ToastType,
  message: string,
  category?: keyof AlertCategories,
  options?: ToastOptions
) => {
  const { shouldShowToast } = useAlertStore.getState()

  if (!shouldShowToast(category)) {
    return
  }

  toast[type](message, options)
}

/**
 * Show a success toast
 */
const success = (message: string, category?: keyof AlertCategories, options?: ToastOptions) => {
  show('success', message, category, options)
}

/**
 * Show an error toast
 */
const error = (message: string, category?: keyof AlertCategories, options?: ToastOptions) => {
  show('error', message, category, options)
}

/**
 * Show a warning toast
 */
const warning = (message: string, category?: keyof AlertCategories, options?: ToastOptions) => {
  show('warning', message, category, options)
}

/**
 * Show an info toast
 */
const info = (message: string, category?: keyof AlertCategories, options?: ToastOptions) => {
  show('info', message, category, options)
}

/**
 * Dismiss all toasts
 */
const dismissAll = () => {
  toast.dismiss()
}

/**
 * Say what a close left resting (D696). The reply to the press and the socket
 * event both carry it, so the text is the id and it is shown once.
 */
const leftover = (message?: string) => {
  if (message) show('warning', message, 'positions', { id: message })
}

/**
 * Say why an order was refused. The reply to the press and the socket event
 * both carry the sentence, so symbol and sentence are the id and it is shown
 * once, whichever arrives last wording it.
 */
const refusal = (
  symbol: string,
  sentence: string,
  category: keyof AlertCategories,
  text: string = sentence
) => {
  show('error', text, category, { id: `refusal:${symbol}:${sentence}` })
}

/**
 * Say a GTT was placed. The reply to the press and the Sandbox socket event
 * both say it, so the trigger id is the toast's id.
 */
const gttPlaced = (symbol: string, triggerId: string, category: keyof AlertCategories) => {
  show('success', `GTT placed for ${symbol}. ID: ${triggerId}`, category, {
    id: `gtt:${triggerId}`,
  })
}

/**
 * Show a dynamic toast based on type
 */
const dynamic = (
  type: ToastType,
  message: string,
  category?: keyof AlertCategories,
  options?: ToastOptions
) => {
  show(type, message, category, options)
}

export const showToast = {
  success,
  error,
  warning,
  leftover,
  refusal,
  gttPlaced,
  info,
  dismissAll,
  dynamic,
  show,
}

// Re-export the raw toast for cases where category filtering is not needed
// (e.g., validation errors that must always show)
export { toast }
