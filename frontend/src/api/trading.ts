import {
  intentOf,
  postKeyed,
  sayIfReplayed,
  screenMode,
  sendKeyed,
  unclearReply,
} from '@/lib/orderIdempotency'
import { refuseWhileServerLost } from '@/stores/serverStore'
import { useThemeStore } from '@/stores/themeStore'
import type {
  ApiResponse,
  BookMode,
  GttOrder,
  Holding,
  MarginData,
  Order,
  OrderStats,
  PlaceGttRequest,
  PlaceOrderRequest,
  PortfolioStats,
  Position,
  PositionStrategies,
  Trade,
} from '@/types/trading'
import { apiClient, webClient } from './client'

export interface QuotesData {
  ask: number
  bid: number
  high: number
  low: number
  ltp: number
  oi: number
  open: number
  prev_close: number
  volume: number
  /** Replay only: `ltp` is an old price (no recent trade). */
  stale?: boolean
}

export interface DepthLevel {
  price: number
  quantity: number
}

export interface DepthData {
  asks: DepthLevel[]
  bids: DepthLevel[]
  high: number
  low: number
  ltp: number
  ltq: number
  oi: number
  open: number
  prev_close: number
  totalbuyqty: number
  totalsellqty: number
  volume: number
}

export interface MultiQuotesSymbol {
  symbol: string
  exchange: string
}

export interface MultiQuotesResult {
  symbol: string
  exchange: string
  data: QuotesData
}

// MultiQuotes API has a different response structure (results at root, not in data)
export interface MultiQuotesApiResponse {
  status: 'success' | 'error'
  results?: MultiQuotesResult[]
  message?: string
}

export interface BasketOrderItem {
  symbol: string
  exchange: string
  action: 'BUY' | 'SELL'
  quantity: number
  pricetype: 'MARKET' | 'LIMIT' | 'SL' | 'SL-M'
  product: 'CNC' | 'NRML' | 'MIS'
  price?: number
  trigger_price?: number
  disclosed_quantity?: number
}

export interface BasketOrderResult {
  symbol: string
  status: 'success' | 'error'
  orderid?: string
  message?: string
  /** The broker reply was lost or unclear: the leg may be live. */
  outcome_unknown?: boolean
}

export interface BasketOrderResponse {
  status: 'success' | 'error'
  message?: string
  results?: BasketOrderResult[]
  /** `semi_auto`: only queued for approval in Action Center, nothing placed. */
  mode?: 'live' | 'analyze' | 'semi_auto'
}

/** How long an unanswered Close, Cancel or Modify holds the next press of it back. */
const REPLY_WAIT_MS = 30_000
/** Sends still waiting for a reply, each with when it was sent. */
const awaiting = new Map<string, number>()

/**
 * A second press before the first is answered can send the same change again while the book is
 * still to move (Trade). Time-boxed, so a reply that never comes cannot hold a cancel or exit back.
 */
async function sendOnceAnswered<T>(
  what: string,
  send: () => Promise<ApiResponse<T>>
): Promise<ApiResponse<T>> {
  const since = awaiting.get(what)
  if (since !== undefined && Date.now() - since < REPLY_WAIT_MS) {
    return {
      status: 'error',
      message: `The first request (${what.split('|').slice(1).join(' ')}) has no reply yet, so it was not sent again. Wait for it, or check your order book and positions.`,
    }
  }
  const sentAt = Date.now()
  awaiting.set(what, sentAt)
  try {
    return await send()
  } finally {
    if (awaiting.get(what) === sentAt) awaiting.delete(what)
  }
}

/** The new-order routes that take an `idempotency_key`. */
const KEYED_PATHS = new Set([
  '/placeorder',
  '/basketorder',
  '/placegttorder',
  '/scalping/api/order',
])

/**
 * The one send of a new order. A screen in Analyze mode says so to the server, which then refuses
 * (409) rather than send it live if the mode was switched on another tab or device meanwhile.
 */
export async function sendConfirmedOrder<T>(
  path: string,
  body: object,
  client: typeof apiClient = apiClient,
  /** The order closes what is held, so it is tried even while the server is not answering. */
  closes = false
): Promise<T> {
  if (!closes) refuseWhileServerLost()
  const paper = useThemeStore.getState().appMode === 'analyzer'
  const order = paper ? { ...body, require_analyze: true } : body
  try {
    if (!KEYED_PATHS.has(path)) return (await client.post<T>(path, order)).data
    const response = await sendKeyed(
      intentOf(path, order),
      (key) => client.post<T>(path, { ...order, idempotency_key: key }),
      (reply) => unclearReply(reply.data)
    )
    sayIfReplayed(response.data)
    return response.data
  } catch (err) {
    // The screen still says Analyze: bring it up to date so the next confirm is for what it shows.
    if ((err as { response?: { status?: number } })?.response?.status === 409) {
      void useThemeStore.getState().syncAppMode()
    }
    throw err
  }
}

export const tradingApi = {
  /**
   * Get real-time quotes for a symbol
   */
  getQuotes: async (
    apiKey: string,
    symbol: string,
    exchange: string
  ): Promise<ApiResponse<QuotesData>> => {
    const response = await apiClient.post<ApiResponse<QuotesData>>('/quotes', {
      apikey: apiKey,
      symbol,
      exchange,
    })
    return response.data
  },

  /**
   * Get real-time quotes for multiple symbols
   */
  getMultiQuotes: async (
    apiKey: string,
    symbols: MultiQuotesSymbol[]
  ): Promise<MultiQuotesApiResponse> => {
    const response = await apiClient.post<MultiQuotesApiResponse>('/multiquotes', {
      apikey: apiKey,
      symbols,
    })
    return response.data
  },

  /**
   * Get market depth for a symbol (5-level order book)
   */
  getDepth: async (
    apiKey: string,
    symbol: string,
    exchange: string
  ): Promise<ApiResponse<DepthData>> => {
    const response = await apiClient.post<ApiResponse<DepthData>>('/depth', {
      apikey: apiKey,
      symbol,
      exchange,
    })
    return response.data
  },

  /**
   * Get margin/funds data
   */
  getFunds: async (apiKey: string): Promise<ApiResponse<MarginData>> => {
    const response = await apiClient.post<ApiResponse<MarginData>>('/funds', {
      apikey: apiKey,
    })
    return response.data
  },

  /**
   * Get positions. `mode` is `analyze` for the Sandbox book and absent for the broker's.
   */
  getPositions: async (
    apiKey: string
  ): Promise<ApiResponse<Position[]> & { mode?: 'live' | 'analyze' }> => {
    const response = await apiClient.post<ApiResponse<Position[]> & { mode?: 'live' | 'analyze' }>(
      '/positionbook',
      {
        apikey: apiKey,
      }
    )
    return response.data
  },

  /**
   * Get what each strategy holds in one mode (uses session auth)
   */
  getPositionStrategies: async (mode: BookMode): Promise<PositionStrategies> => {
    const response = await webClient.get<PositionStrategies>('/positions/strategies', {
      params: { mode },
    })
    return response.data
  },

  /**
   * Say which mode a strategy's undecided legs belong to (uses session auth with CSRF)
   */
  settleUndecidedStrategy: async (strategy: string, mode: BookMode): Promise<ApiResponse<void>> => {
    const response = await webClient.post<ApiResponse<void>>('/positions/strategies/undecided', {
      strategy,
      mode,
    })
    return response.data
  },

  /**
   * Get order book
   */
  getOrders: async (
    apiKey: string
  ): Promise<ApiResponse<{ orders: Order[]; statistics: OrderStats }>> => {
    const response = await apiClient.post<ApiResponse<{ orders: Order[]; statistics: OrderStats }>>(
      '/orderbook',
      {
        apikey: apiKey,
      }
    )
    return response.data
  },

  /**
   * Get trade book
   */
  getTrades: async (apiKey: string): Promise<ApiResponse<Trade[]>> => {
    const response = await apiClient.post<ApiResponse<Trade[]>>('/tradebook', {
      apikey: apiKey,
    })
    return response.data
  },

  /**
   * Get holdings
   */
  getHoldings: async (
    apiKey: string
  ): Promise<ApiResponse<{ holdings: Holding[]; statistics: PortfolioStats }>> => {
    const response = await apiClient.post<
      ApiResponse<{ holdings: Holding[]; statistics: PortfolioStats }>
    >('/holdings', {
      apikey: apiKey,
    })
    return response.data
  },

  /**
   * Place order
   */
  // placeorder answers with the orderid at the top level, not under `data`.
  placeOrder: async (
    order: PlaceOrderRequest,
    closes = false
  ): Promise<ApiResponse<{ orderid: string }> & { orderid?: string }> =>
    sendConfirmedOrder<ApiResponse<{ orderid: string }> & { orderid?: string }>(
      '/placeorder',
      { ...order },
      apiClient,
      closes
    ),

  /**
   * Place a basket of orders in one call. Each item is independent — the
   * backend returns a per-order `results[]` so partial success is possible.
   */
  placeBasketOrder: async (
    apiKey: string,
    strategy: string,
    orders: BasketOrderItem[]
  ): Promise<BasketOrderResponse> =>
    sendConfirmedOrder<BasketOrderResponse>('/basketorder', { apikey: apiKey, strategy, orders }),

  /**
   * Modify order (uses session auth with CSRF)
   */
  modifyOrder: async (
    orderid: string,
    orderData: {
      symbol: string
      exchange: string
      action: string
      product: string
      pricetype: string
      quantity: number
      price?: number
      trigger_price?: number
      disclosed_quantity?: number
    }
  ): Promise<ApiResponse<{ orderid: string }>> =>
    sendOnceAnswered(`modify|${screenMode()}|${orderid}`, () =>
      postKeyed('/modify_order', { orderid, ...orderData })
    ),

  /**
   * Cancel order (uses session auth with CSRF)
   */
  cancelOrder: async (orderid: string): Promise<ApiResponse<{ orderid: string }>> =>
    sendOnceAnswered(`cancel|${screenMode()}|${orderid}`, () =>
      postKeyed('/cancel_order', { orderid })
    ),

  /**
   * Close a specific position (uses session auth with CSRF). With `mode`, the
   * server closes nothing and answers 409 `mode_changed` when it is in the other.
   */
  closePosition: async (
    symbol: string,
    exchange: string,
    product: string,
    mode?: BookMode
  ): Promise<ApiResponse<void>> =>
    // Uses the web route which handles session-based auth with CSRF
    sendOnceAnswered(
      ['close', mode ?? screenMode(), symbol, exchange, product].join('|'),
      () => postKeyed('/close_position', { symbol, exchange, product, mode })
    ),

  /**
   * Close all positions (uses session auth with CSRF). `mode` as in closePosition.
   */
  closeAllPositions: async (mode?: BookMode): Promise<ApiResponse<void>> =>
    postKeyed('/close_all_positions', { mode }),

  /**
   * Cancel all orders (uses session auth with CSRF)
   */
  cancelAllOrders: async (): Promise<ApiResponse<void>> =>
    sendOnceAnswered(`cancel-all|${screenMode()}`, () => postKeyed('/cancel_all_orders', {})),

  /**
   * Get the GTT (Good Till Triggered) order book — active triggers + recent history.
   */
  getGttOrderbook: async (
    apiKey: string,
    status: 'active' | 'all' = 'active'
  ): Promise<ApiResponse<GttOrder[]>> => {
    const response = await apiClient.post<ApiResponse<GttOrder[]>>('/gttorderbook', {
      apikey: apiKey,
      status,
    })
    return response.data
  },

  /** Place a GTT through the API door, so it meets the mode, approval and order limits an API GTT does. */
  placeGttOrder: async (
    gtt: PlaceGttRequest
  ): Promise<{ status: string; mode?: string; message?: string; trigger_id?: string }> =>
    sendConfirmedOrder<{ status: string; mode?: string; message?: string; trigger_id?: string }>(
      '/placegttorder',
      gtt
    ),

  /**
   * Cancel an active GTT trigger (uses session auth with CSRF).
   */
  cancelGttOrder: async (triggerId: string): Promise<ApiResponse<{ trigger_id: string }>> =>
    postKeyed('/cancel_gtt_order', { trigger_id: triggerId }),

  /**
   * Modify an active GTT trigger (uses session auth with CSRF).
   * Flat replacement body — same shape as PlaceGTTOrder plus trigger_id.
   * last_price is fetched server-side from the broker's quotes endpoint.
   */
  modifyGttOrder: async (
    triggerId: string,
    payload: {
      symbol: string
      exchange: string
      trigger_type: 'SINGLE' | 'OCO'
      action: 'BUY' | 'SELL' | string
      product: string
      quantity: number
      pricetype: string
      price: number
      triggerprice_sl: number
      triggerprice_tg: number
      stoploss?: number | null
      target?: number | null
      strategy?: string
    }
  ): Promise<ApiResponse<{ trigger_id: string }>> =>
    postKeyed('/modify_gtt_order', { trigger_id: triggerId, ...payload }),
}
