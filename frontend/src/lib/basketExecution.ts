import { useCallback, useRef, useState } from 'react'
import { type BasketOrderItem, type BasketOrderResult, tradingApi } from '@/api/trading'
import { serverSentence } from '@/lib/serverSentence'
import { isLegExecutable, type StrategyLeg } from '@/lib/strategyMath'
import { showToast } from '@/utils/toast'

/**
 * The one basket-execution path (D306). ExecuteBasketDialog and
 * ExecutePlanWizard both build rows, snap ticks, build the payload, submit and
 * handle the per-leg result here. Do not call tradingApi.placeBasketOrder
 * anywhere else.
 */

export type PriceType = 'LIMIT' | 'MARKET'
export type ProductType = 'NRML' | 'MIS'

export interface BasketRow {
  legId: string
  contractKey: string
  include: boolean
  symbol: string
  action: 'BUY' | 'SELL'
  segment: 'OPTION' | 'FUTURE'
  optionType?: 'CE' | 'PE'
  /** Lots the user buys/sells. Contract quantity = lots x lotSize. */
  lots: number
  lotSize: number
  price: number | null
  tickSize: number
}

/**
 * Ceiling on one leg's contract quantity. The exchange freeze limit is per symbol and lives in the backend
 * (qty_freeze_db); no frontend constant exists, so this is a documented sanity cap, well above any real index
 * freeze limit (NIFTY ~1800 contracts) and far below a fat-finger or overflow value.
 */
export const MAX_LEG_QUANTITY = 100_000

function toScaledInteger(value: number): { coefficient: bigint; exponent: number } {
  const [significand, exponentText] = value.toString().toLowerCase().split('e')
  const decimalPoint = significand.indexOf('.')
  const fractionDigits = decimalPoint === -1 ? 0 : significand.length - decimalPoint - 1
  return {
    coefficient: BigInt(significand.replace('.', '')),
    exponent: (exponentText ? Number(exponentText) : 0) - fractionDigits,
  }
}

/** Snap `value` to the nearest multiple of `tick` with exact decimal half-up rounding. */
export function roundToTick(value: number, tick: number): number | null {
  if (!Number.isFinite(value) || value <= 0) return null
  if (!Number.isFinite(tick) || tick <= 0) return null
  const valueParts = toScaledInteger(value)
  const tickParts = toScaledInteger(tick)
  let numerator = valueParts.coefficient
  let denominator = tickParts.coefficient
  if (valueParts.exponent > tickParts.exponent) {
    numerator *= 10n ** BigInt(valueParts.exponent - tickParts.exponent)
  } else if (tickParts.exponent > valueParts.exponent) {
    denominator *= 10n ** BigInt(tickParts.exponent - valueParts.exponent)
  }
  let multiples = numerator / denominator
  if ((numerator % denominator) * 2n >= denominator) multiples += 1n
  const rounded = Number(`${multiples * tickParts.coefficient}e${tickParts.exponent}`)
  return Number.isFinite(rounded) && rounded > 0 ? rounded : null
}

export function contractKey(leg: StrategyLeg): string {
  return [
    leg.id,
    leg.exchange ?? '',
    leg.symbol,
    leg.segment,
    leg.expiry,
    leg.strike ?? '',
    leg.optionType ?? '',
    leg.side,
  ].join('|')
}

export function rowFromLeg(leg: StrategyLeg): BasketRow {
  if (!isLegExecutable(leg)) throw new Error('Rows require executable legs')
  return {
    legId: leg.id,
    contractKey: contractKey(leg),
    include: true,
    symbol: leg.symbol,
    action: leg.side,
    segment: leg.segment,
    optionType: leg.optionType,
    lots: leg.lots,
    lotSize: leg.lotSize,
    // An option's limit starts at its current price, never the premium it was saved or entered at
    // (that can rest one side of a spread and fill the other). No current price: none, so it blocks.
    price: roundToTick(leg.segment === 'OPTION' ? (leg.marketPrice ?? 0) : leg.price, leg.tickSize),
    tickSize: leg.tickSize,
  }
}

export function hasInvalidLimitPrice(rows: BasketRow[], pricetype: PriceType): boolean {
  return (
    pricetype === 'LIMIT' &&
    rows.some((r) => r.include && (r.price === null || !Number.isFinite(r.price) || r.price <= 0))
  )
}

/**
 * Included rows -> broker orders. Final tick snap here in case Execute was hit
 * before a manually edited price blurred. Returns the offending row when a LIMIT
 * price is missing/invalid (caller refuses; nothing is sent), and refuses an
 * empty selection.
 */
export function buildBasketOrders(
  rows: BasketRow[],
  exchange: string,
  pricetype: PriceType,
  product: ProductType
): { orders: BasketOrderItem[] } | { bad: BasketRow | null } | { badQuantity: BasketRow } {
  const included = rows.filter((r) => r.include)
  if (included.length === 0) return { bad: null }
  // Quantity must be a positive whole number of contracts; 0 / NaN / fractional never reach the broker.
  // lots and lotSize are each positive (a negative pair must not multiply into a positive quantity) and the
  // product is within MAX_LEG_QUANTITY, so an absurd product never reaches the broker.
  const badQuantity = included.find((r) => {
    const q = r.lots * r.lotSize
    return (
      !Number.isInteger(r.lots) ||
      !Number.isInteger(r.lotSize) ||
      r.lots <= 0 ||
      r.lotSize <= 0 ||
      !Number.isSafeInteger(q) ||
      q > MAX_LEG_QUANTITY
    )
  })
  if (badQuantity) return { badQuantity }
  const normalized = included.map((row) => ({
    row,
    price: pricetype === 'LIMIT' ? roundToTick(row.price ?? 0, row.tickSize) : 0,
  }))
  if (pricetype === 'LIMIT') {
    const bad = normalized.find(({ price }) => price === null || price <= 0)
    if (bad) return { bad: bad.row }
  }
  return {
    orders: normalized.map(({ row, price }) => ({
      symbol: row.symbol,
      exchange,
      action: row.action,
      quantity: row.lots * row.lotSize,
      pricetype,
      product,
      price: price ?? 0,
      trigger_price: 0,
    })),
  }
}

export interface BasketOutcome {
  results: BasketOrderResult[]
  /** Symbols of legs the broker rejected: a partial basket leaves these unfilled. */
  unfilled: string[]
}

/**
 * Match broker results to the orders we sent. The backend returns results
 * keyed by symbol only (BUYs first, completion order, a failed leg may be
 * dropped), so index/count matching is wrong. Each order consumes one
 * `success` result with its symbol; any order left without one is unfilled.
 */
export function unfilledSymbols(orders: BasketOrderItem[], results: BasketOrderResult[]): string[] {
  const ok = new Map<string, number>()
  for (const r of results) if (r.status === 'success') ok.set(r.symbol, (ok.get(r.symbol) ?? 0) + 1)
  const unfilled: string[] = []
  for (const o of orders) {
    const n = ok.get(o.symbol) ?? 0
    if (n > 0) ok.set(o.symbol, n - 1)
    else unfilled.push(o.symbol)
  }
  return unfilled
}

const QUEUED_NOTICE =
  'Queued for approval in Action Center: nothing is placed yet. Approve or reject it there; do not submit it again.'
const UNKNOWN_NOTICE =
  'No clear answer from the server: the order may have been placed or queued. Check the order book and Action Center before sending it again.'

/**
 * True when nothing was placed: the server answered with a clear refusal (a 4xx, a timeout excepted), or the
 * caller's own send route marked the failure `outcomeUnknown: false`.
 */
function refused(err: unknown): boolean {
  if ((err as { outcomeUnknown?: boolean } | null)?.outcomeUnknown === false) return true
  const status = (err as { response?: { status?: number } } | null)?.response?.status
  return status !== undefined && status >= 400 && status < 500 && status !== 408
}

export const NO_STOP_NOTICE =
  'No stop or target was set for this order. If it reached the broker, check Positions and set the stop or close it.'

/** What to add when an entry that wanted a stop got no clear answer: it may be open with none. */
export function unsetStopNotice(err: unknown, stopWanted: boolean): string | null {
  return stopWanted && !refused(err) ? NO_STOP_NOTICE : null
}

export const UNKNOWN_CHANGE_NOTICE =
  'No clear answer from the server: the request may have gone through. Check the order book and positions before sending it again.'

/** `failedChange` for an axios failure: the server's sentence, else the error's own words when it refused. */
export function failedRequest(error: unknown, fallback: string): string {
  const err = error as { response?: { data?: { message?: string } } } | null
  return failedChange(error, err?.response?.data?.message, fallback)
}

/**
 * What to say when a change to an order or a position (modify, cancel, close, approve) failed: the server's
 * own words when it gave some, `fallback` when it clearly refused, and otherwise that it may have happened.
 */
export function failedChange(
  error: unknown,
  said: string | null | undefined,
  fallback: string
): string {
  if (said) return said
  return refused(error) ? fallback : UNKNOWN_CHANGE_NOTICE
}

export function useBasketSubmit() {
  const [submitting, setSubmitting] = useState(false)
  const [sent, setSent] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const [results, setResults] = useState<BasketOrderResult[] | null>(null)
  const [unfilled, setUnfilled] = useState<string[]>([])
  const sentRef = useRef(false)
  const inFlight = useRef(false)

  /** A fresh open. Ignored while a send is in flight: closing the screen does not recall it. */
  const reset = useCallback(() => {
    if (inFlight.current) return
    sentRef.current = false
    setSent(false)
    setNotice(null)
    setResults(null)
    setUnfilled([])
  }, [])

  const release = () => {
    sentRef.current = false
    setSent(false)
  }

  /**
   * The one send of this screen (OpenAlgo never deduplicates an order). It stays locked until `reset` unless
   * nothing can have been placed. Returns null when there is no reply to read: locked already, refused,
   * queued for approval, or unknown.
   */
  const sendOnce = async <T extends { status: string; mode?: string; message?: string }>(
    send: () => Promise<T>,
    failText: string,
    report: (message: string) => void = (message) => showToast.error(message)
  ): Promise<T | null> => {
    if (sentRef.current) return null
    sentRef.current = true
    inFlight.current = true
    setSent(true)
    setNotice(null)
    setSubmitting(true)
    try {
      const resp = await send()
      if (resp.status !== 'success') release()
      else if (resp.mode === 'semi_auto') {
        setNotice(QUEUED_NOTICE)
        return null
      }
      return resp
    } catch (err) {
      if (refused(err)) {
        release()
        const data = (err as { response?: { data?: { message?: string } } }).response?.data
        const said = data?.message ?? (err instanceof Error ? err.message : failText)
        report(serverSentence(err, said))
      } else {
        setNotice(UNKNOWN_NOTICE)
        report(UNKNOWN_NOTICE)
      }
      return null
    } finally {
      inFlight.current = false
      setSubmitting(false)
    }
  }

  /** Returns the outcome when the broker answered, null when there is no per-leg result to read. */
  const submit = async (
    apiKey: string,
    strategyName: string,
    rows: BasketRow[],
    exchange: string,
    pricetype: PriceType,
    product: ProductType,
    onBadPrice?: (row: BasketRow) => void
  ): Promise<BasketOutcome | null> => {
    if (!apiKey || strategyName.trim().length === 0) return null
    const built = buildBasketOrders(rows, exchange, pricetype, product)
    if ('badQuantity' in built) {
      onBadPrice?.(built.badQuantity)
      showToast.error(
        `${built.badQuantity.symbol}: quantity must be a positive whole number of lots`
      )
      return null
    }
    if ('bad' in built) {
      if (built.bad) {
        onBadPrice?.(built.bad)
        showToast.error(`${built.bad.symbol}: LIMIT needs a valid price`)
      }
      return null
    }
    const resp = await sendOnce(
      () => tradingApi.placeBasketOrder(apiKey, strategyName.trim(), built.orders),
      'Basket order failed'
    )
    if (!resp) return null
    if (resp.status !== 'success') {
      showToast.error(resp.message || 'Basket order failed')
      return null
    }
    // Top-level status is "success" even when individual legs were rejected:
    // the per-leg results are the truth, so a rejected leg must be loud.
    const list = resp.results ?? []
    const failedSymbols = unfilledSymbols(built.orders, list)
    const modeNote = resp.mode === 'analyze' ? ' (analyzer, no real orders)' : ''
    setResults(list)
    setUnfilled(failedSymbols)
    // Every leg clearly refused: nothing is at the broker, so a corrected basket may go.
    if (list.length > 0 && list.every((r) => r.status === 'error' && !r.outcome_unknown)) release()
    const sentCount = built.orders.length
    if (list.length === 0) {
      showToast.error('Basket response carried no per-leg results; check the order book')
    } else if (failedSymbols.length > 0) {
      showToast.error(
        `Basket partial: ${sentCount - failedSymbols.length} ok, ${failedSymbols.length} rejected or unconfirmed (of ${sentCount})${modeNote}. Review the legs and close any filled leg.`
      )
    } else {
      showToast.success(`Basket placed: ${sentCount}/${sentCount} orders${modeNote}`)
    }
    return { results: list, unfilled: failedSymbols }
  }

  return { submitting, sent, notice, results, unfilled, submit, sendOnce, reset }
}
