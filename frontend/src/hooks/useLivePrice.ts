import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { type QuotesData, tradingApi } from '@/api/trading'
import { useFeedQuiet } from '@/hooks/useFeedQuiet'
import { useMarketData } from '@/hooks/useMarketData'
import { useMarketStatus } from '@/hooks/useMarketStatus'
import { usePageVisibility } from '@/hooks/usePageVisibility'
import { useAuthStore } from '@/stores/authStore'
import { useServerLost } from '@/stores/serverStore'

/**
 * Base interface for items that can have live price data
 */
export interface PriceableItem {
  symbol: string
  exchange: string
  ltp?: number
  /** Replay only: `ltp` is an old price; P&L is still marked on it (D671). */
  stale?: boolean
  pnl?: number
  pnlpercent?: number
  quantity?: number
  average_price?: number
  today_realized_pnl?: number // Sandbox: today's realized P&L from closed partial trades
  lot_size?: number // Contract multiplier (e.g. 0.01 for Delta Exchange ETHUSD.P)
}

/**
 * Configuration options for useLivePrice hook
 */
export interface UseLivePriceOptions {
  /** Whether the hook is enabled (default: true) */
  enabled?: boolean
  /** Time in ms after which WebSocket data is considered stale (default: 5000) */
  staleThreshold?: number
  /** Whether to use MultiQuotes API as fallback when WebSocket unavailable (default: true) */
  useMultiQuotesFallback?: boolean
  /** Interval in ms to refresh MultiQuotes data (default: 30000) */
  multiQuotesRefreshInterval?: number
  /** Pause WebSocket and polling when tab is hidden (default: true) */
  pauseWhenHidden?: boolean
  /** Time in ms to wait before pausing when hidden (default: 5000) */
  pauseDelay?: number
}

/**
 * Return type for useLivePrice hook
 */
export interface UseLivePriceResult<T extends PriceableItem> {
  /** Enhanced items with real-time LTP and recalculated PnL */
  data: T[]
  /** Whether real-time data is available (WebSocket connected AND market open) */
  isLive: boolean
  /** Connected in market hours with no price for `FEED_QUIET_MS` */
  isQuiet: boolean
  /** Whether WebSocket is connected */
  isConnected: boolean
  /** Whether WebSocket is paused due to tab being hidden */
  isPaused: boolean
  /** Whether using REST API fallback instead of WebSocket */
  isFallbackMode: boolean
  /** Whether any market is currently open */
  isAnyMarketOpen: boolean
  /** Map of MultiQuotes data for external access if needed */
  multiQuotes: Map<string, QuotesData>
  /** Manually refresh MultiQuotes data */
  refreshMultiQuotes: () => Promise<void>
}

/** The same quotes, each marked old: a failed read must not leave them looking current. */
export function markStale(quotes: Map<string, QuotesData>): Map<string, QuotesData> {
  return new Map([...quotes].map(([key, quote]) => [key, { ...quote, stale: true }]))
}

/**
 * Centralized hook for real-time price data with automatic fallback.
 *
 * Priority chain:
 * 1. WebSocket LTP (when market is open and data is fresh)
 * 2. MultiQuotes API (fallback when WebSocket unavailable)
 * 3. REST API data (baseline from initial fetch)
 *
 * @example
 * ```tsx
 * const { data: enhancedHoldings, isLive } = useLivePrice(holdings, {
 *   enabled: holdings.length > 0,
 *   useMultiQuotesFallback: true,
 * });
 * ```
 */
export function useLivePrice<T extends PriceableItem>(
  items: T[],
  options: UseLivePriceOptions = {}
): UseLivePriceResult<T> {
  const {
    enabled = true,
    staleThreshold = 5000,
    useMultiQuotesFallback = true,
    multiQuotesRefreshInterval = 30000,
    pauseWhenHidden = true,
  } = options

  const { apiKey } = useAuthStore()
  const { isMarketOpen, isAnyMarketOpen } = useMarketStatus()
  const { isVisible, wasHidden, timeSinceHidden } = usePageVisibility()
  const anyMarketOpen = isAnyMarketOpen()

  // State for MultiQuotes fallback data
  const [multiQuotes, setMultiQuotes] = useState<Map<string, QuotesData>>(new Map())

  // Track last fetch time for visibility-aware refresh
  const lastFetchRef = useRef<number>(Date.now())

  // Extract symbols for WebSocket subscription
  const symbols = useMemo(
    () =>
      items.map((item) => ({
        symbol: item.symbol,
        exchange: item.exchange,
      })),
    [items]
  )

  // WebSocket market data - connect when enabled, with visibility awareness
  const {
    data: marketData,
    isConnected: wsConnected,
    isPaused: wsPaused,
    isFallbackMode,
  } = useMarketData({
    symbols,
    mode: 'LTP',
    enabled: enabled && items.length > 0,
  })

  // Effective live status. Replay ticks are live whatever the wall clock says.
  const replaying = items.some((i) => marketData.get(`${i.exchange}:${i.symbol}`)?.data?.simulated)
  const serverLost = useServerLost()
  const marketOn = wsConnected && (anyMarketOpen || replaying) && !wsPaused && !serverLost
  const silent = useFeedQuiet(marketData)
  const isLive = marketOn && !silent
  /** Open and in market hours, but no price lately: not the same as a market that is shut. */
  const isQuiet = marketOn && silent && items.length > 0

  /**
   * Fetch MultiQuotes data from API
   */
  const fetchMultiQuotes = useCallback(async () => {
    if (!apiKey || items.length === 0 || !useMultiQuotesFallback) return

    try {
      const symbolsList = items.map((item) => ({
        symbol: item.symbol,
        exchange: item.exchange,
      }))

      const response = await tradingApi.getMultiQuotes(apiKey, symbolsList)

      if (response.status === 'success' && response.results) {
        const quotesMap = new Map<string, QuotesData>()
        response.results.forEach((result) => {
          const key = `${result.exchange}:${result.symbol}`
          if (result.data) {
            quotesMap.set(key, result.data)
          }
        })
        setMultiQuotes(quotesMap)
      } else setMultiQuotes(markStale)
    } catch {
      // The kept prices are no longer being read: say they are old.
      setMultiQuotes(markStale)
    }
  }, [apiKey, items, useMultiQuotesFallback])

  // Fetch MultiQuotes on mount and when items change
  // Visibility-aware: pause polling when tab is hidden
  useEffect(() => {
    if (!enabled || items.length === 0 || !useMultiQuotesFallback) return

    // Don't poll when hidden (if pauseWhenHidden is true)
    if (pauseWhenHidden && !isVisible) return

    // Initial fetch
    fetchMultiQuotes()
    lastFetchRef.current = Date.now()

    // Set up periodic refresh
    const interval = setInterval(() => {
      fetchMultiQuotes()
      lastFetchRef.current = Date.now()
    }, multiQuotesRefreshInterval)

    return () => clearInterval(interval)
  }, [
    enabled,
    items.length,
    useMultiQuotesFallback,
    fetchMultiQuotes,
    multiQuotesRefreshInterval,
    pauseWhenHidden,
    isVisible,
  ])

  // Refresh MultiQuotes immediately when tab becomes visible after being hidden
  useEffect(() => {
    if (!wasHidden || !isVisible || !useMultiQuotesFallback || !enabled) return

    // If we were hidden for more than the refresh interval, fetch immediately
    if (timeSinceHidden > multiQuotesRefreshInterval) {
      fetchMultiQuotes()
      lastFetchRef.current = Date.now()
    }
  }, [
    wasHidden,
    isVisible,
    timeSinceHidden,
    multiQuotesRefreshInterval,
    useMultiQuotesFallback,
    enabled,
    fetchMultiQuotes,
  ])

  /**
   * Enhance items with real-time LTP and recalculated P&L
   * Priority: WebSocket (fresh + market open) → MultiQuotes → REST API
   *
   * For open positions (qty != 0): P&L and P&L% are recalculated using live LTP
   * For closed positions (qty = 0): P&L and P&L% from REST API (realized values)
   */
  const enhancedData = useMemo(() => {
    return items.map((item) => {
      const key = `${item.exchange}:${item.symbol}`
      const wsData = marketData.get(key)
      const mqData = multiQuotes.get(key)

      const qty = item.quantity || 0
      const avgPrice = item.average_price || 0

      // A replay tick is current even when the real market is closed
      const exchangeMarketOpen = wsData?.data?.simulated || isMarketOpen(item.exchange)

      // Check if WebSocket LTP is fresh AND market is open
      const hasWsData =
        exchangeMarketOpen &&
        wsData?.data?.ltp &&
        wsData.lastUpdate &&
        Date.now() - wsData.lastUpdate < staleThreshold

      // Check if we have MultiQuotes data (fallback when WebSocket not available)
      const hasMqData = !hasWsData && mqData?.ltp

      // Determine the best available LTP source
      let currentLtp: number | undefined
      let dataSource: 'websocket' | 'multiquotes' | 'rest' = 'rest'
      // The position book carries no flag: its price is as old as the quote says
      let stale = mqData?.stale

      if (hasWsData && wsData?.data?.ltp) {
        currentLtp = wsData.data.ltp
        stale = wsData.data.stale
        dataSource = 'websocket'
      } else if (hasMqData && mqData?.ltp) {
        currentLtp = mqData.ltp
        dataSource = 'multiquotes'
      } else {
        currentLtp = item.ltp
        dataSource = 'rest'
      }

      // For closed positions (qty=0), preserve ALL REST API values including LTP
      // This ensures P&L% calculation remains stable (realized values don't change)
      //
      // Gated on the field being PRESENT, not just falsy. `quantity` is optional
      // on PriceableItem, and an item that never carried one is not a position
      // at all -- a watchlist row, say. Those must still take live prices, and
      // `item.quantity || 0` reads the same 0 for both cases.
      if (item.quantity !== undefined && qty === 0) {
        return {
          ...item,
          // Keep item.ltp from REST API - don't update with live data
          // This prevents P&L% from recalculating with changing LTP
          stale: mqData?.stale,
          _dataSource: 'rest',
        } as T & { _dataSource: string }
      }

      // For open positions: recalculate P&L and P&L% using live LTP
      // This ensures real-time updates as LTP changes
      let calculatedPnl = item.pnl || 0
      let calculatedPnlPercent = item.pnlpercent || 0

      // Get today's realized P&L if available (from sandbox mode)
      // This ensures cumulative P&L (realized + unrealized) is shown correctly
      const todayRealizedPnl = item.today_realized_pnl || 0

      if (currentLtp && avgPrice > 0) {
        // Contract multiplier: e.g. 0.01 for Delta Exchange ETHUSD.P (1 lot = 0.01 ETH)
        // Defaults to 1 for all standard brokers where qty is already in underlying units
        const lotSize = item.lot_size ?? 1

        // Calculate unrealized P&L based on position direction
        // Long (qty > 0): profit when ltp > avgPrice
        // Short (qty < 0): profit when ltp < avgPrice
        let unrealizedPnl: number
        if (qty > 0) {
          unrealizedPnl = (currentLtp - avgPrice) * qty * lotSize
        } else {
          unrealizedPnl = (avgPrice - currentLtp) * Math.abs(qty) * lotSize
        }

        // Total P&L = today's realized (from partial closes) + current unrealized
        calculatedPnl = todayRealizedPnl + unrealizedPnl

        // P&L% is the open position's own: realized from earlier rounds is not in it
        const investment = Math.abs(avgPrice * qty * lotSize)
        calculatedPnlPercent = investment > 0 ? (unrealizedPnl / investment) * 100 : 0
      }

      return {
        ...item,
        ltp: currentLtp,
        stale,
        pnl: calculatedPnl,
        pnlpercent: calculatedPnlPercent,
        _dataSource: dataSource,
      } as T & { _dataSource: string }
    })
  }, [items, marketData, multiQuotes, isMarketOpen, staleThreshold])

  return {
    data: enhancedData,
    isLive,
    isQuiet,
    isConnected: wsConnected,
    isPaused: wsPaused,
    isFallbackMode,
    isAnyMarketOpen: anyMarketOpen,
    multiQuotes,
    refreshMultiQuotes: fetchMultiQuotes,
  }
}

/**
 * Which of these contracts' prices are old (D752), for a row whose price comes from a source that
 * carries no flag: the strategy book, the engine's leg frame, the sandbox P&L. Only the flag is
 * taken; the row keeps its own price.
 */
export function useStaleContracts(
  contracts: ReadonlyArray<{ symbol?: string | null; exchange?: string | null }>,
  enabled = true
): (symbol: string, exchange: string) => boolean {
  const key = [
    ...new Set(
      contracts.flatMap((c) => (c.symbol && c.exchange ? [`${c.exchange}:${c.symbol}`] : []))
    ),
  ]
    .sort()
    .join(',')
  // Stable while the set of contracts is: a new array each live frame would refetch every frame.
  const items = useMemo<PriceableItem[]>(
    () =>
      key
        ? key.split(',').map((one) => {
            const at = one.indexOf(':')
            return { exchange: one.slice(0, at), symbol: one.slice(at + 1) }
          })
        : [],
    [key]
  )
  const { data } = useLivePrice(items, { enabled: enabled && items.length > 0 })
  return useCallback(
    (symbol: string, exchange: string) =>
      data.some((d) => d.symbol === symbol && d.exchange === exchange && !!d.stale),
    [data]
  )
}

/**
 * Calculate aggregated stats from items with live price data
 */
export function calculateLiveStats<T extends PriceableItem>(
  items: T[],
  originalStats?: {
    totalholdingvalue?: number
    totalinvvalue?: number
    totalprofitandloss?: number
    totalpnlpercentage?: number
  }
) {
  if (!originalStats) return null

  let totalPnl = 0
  let totalInvestment = 0
  let totalHoldingValue = 0

  items.forEach((item) => {
    totalPnl += item.pnl || 0
    const avgPrice = item.average_price || 0
    const qty = item.quantity || 0
    const ltp = item.ltp || avgPrice
    totalInvestment += avgPrice * qty
    totalHoldingValue += ltp * qty
  })

  const totalPnlPercent = totalInvestment > 0 ? (totalPnl / totalInvestment) * 100 : 0

  return {
    ...originalStats,
    totalholdingvalue: totalHoldingValue,
    totalinvvalue: totalInvestment,
    totalprofitandloss: totalPnl,
    totalpnlpercentage: totalPnlPercent,
  }
}
