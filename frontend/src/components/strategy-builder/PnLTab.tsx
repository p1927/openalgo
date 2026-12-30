import { useEffect, useMemo, useRef, useState } from 'react'
import type { PlanCharges } from '@/components/strategy-builder/ChargesBreakdown'
import { StaleMark } from '@/components/ui/stale-mark'
import {
  Table,
  TableBody,
  TableCell,
  TableFooter,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { useMarketData } from '@/hooks/useMarketData'
import { useMediaQuery } from '@/hooks/useMediaQuery'
import { PHONE_QUERY } from '@/lib/breakpoints'
import { isLegClosed, type StrategyLeg } from '@/lib/strategyMath'
import { chargeCurrencySymbol } from '@/lib/tradeCharges'
import { cn } from '@/lib/utils'
import { FEED_TAG, MICRO_LABEL, RULE, sideChipClass } from './tags'

export interface PnLTabProps {
  legs: StrategyLeg[]
  /** F&O exchange (NFO/BFO/MCX) used to subscribe leg symbols on the WebSocket. */
  fnoExchange: string
  /** Snapshot prices from the option chain — used only until the first WS tick. */
  fallbackPrices: Record<string, number>
  /** Leg ids whose snapshot price is an old replay price. */
  fallbackStale?: Set<string>
  formatCurrency: (value: number) => string
  /** Live brokerage/GST breakdown — shown below the P&L table. */
  planCharges?: PlanCharges
  /**
   * Per-leg ENTRY charge map (leg.id → total charges). When supplied, the
   * table adds a "Net" column showing per-leg P&L after that leg's charges,
   * and the footer grows a matching `Total - per-leg charges` total above the
   * existing entry-charges row.
   */
  perLegChargesMap?: Record<string, number>
}

/** Briefly highlight a cell whenever its numeric value changes (WS tick). */
function useFlashOnChange(value: number | undefined): 'up' | 'down' | null {
  const prev = useRef<number | undefined>(value)
  const [flash, setFlash] = useState<'up' | 'down' | null>(null)

  useEffect(() => {
    if (value === undefined || prev.current === undefined) {
      prev.current = value
      return
    }
    if (value !== prev.current) {
      setFlash(value > prev.current ? 'up' : 'down')
      prev.current = value
      const t = setTimeout(() => setFlash(null), 450)
      return () => clearTimeout(t)
    }
  }, [value])

  return flash
}

function PriceCell({
  value,
  stale,
  isClosed,
  formatCurrency,
}: {
  value: number | undefined
  stale?: boolean
  isClosed: boolean
  formatCurrency: (value: number) => string
}) {
  const flash = useFlashOnChange(isClosed ? undefined : value)
  if (isClosed || value === undefined) {
    return <span className="text-text-3">--</span>
  }
  // A tick cue, not money: the flash is a raised ground, never green or red.
  return (
    <span
      className={cn(
        'inline-block rounded-sm px-1 font-mono tabular-nums transition-colors duration-300',
        flash && 'bg-raised'
      )}
    >
      {formatCurrency(value)}
      <StaleMark stale={stale} />
    </span>
  )
}

function PnlCell({
  value,
  formatCurrency,
}: {
  value: number | null
  formatCurrency: (value: number) => string
}) {
  const flash = useFlashOnChange(value ?? undefined)
  if (value === null) return <span className="text-text-3">--</span>
  return (
    <span
      className={cn(
        'inline-block rounded-sm px-1 font-mono tabular-nums transition-colors duration-300',
        value > 0 && 'text-profit',
        value < 0 && 'text-loss',
        flash && 'bg-raised'
      )}
    >
      {formatCurrency(value)}
    </span>
  )
}

const HEAD = 'h-8 text-xs leading-4 font-medium tracking-[0.06em] text-text-3 uppercase'

/** One P&L row: the leg, its current price (open legs only) and its P&L. */
interface PnlRow {
  leg: StrategyLeg
  current: number | undefined
  stale: boolean // `current` is an old replay price; `pnl` is still marked on it (D671)
  pnl: number | null // null: no price to mark an open leg on
  netPnl: number | null
  legCharge: number
  isClosed: boolean
}

/** A charges line under the total: what is taken off, and what is left. */
interface ChargeLine {
  label: string
  value: number
  isCharge?: boolean
  /** Currency sign of a charge, as the server answered it. */
  symbol?: string
  testId?: string
}

function ChargeValue({
  line,
  formatCurrency,
}: {
  line: ChargeLine
  formatCurrency: (value: number) => string
}) {
  if (!line.isCharge) return <PnlCell value={line.value} formatCurrency={formatCurrency} />
  return (
    <span className="font-mono text-warning tabular-nums">
      −{line.symbol}
      {line.value.toLocaleString('en-IN', { maximumFractionDigits: 2 })}
    </span>
  )
}

/** Below 768 each leg is two lines: the contract and its P&L, then its prices. */
function PnlPhoneList({
  rows,
  total,
  totalLabel,
  chargeLines,
  formatCurrency,
}: {
  rows: PnlRow[]
  total: number
  totalLabel: string
  chargeLines: ChargeLine[]
  formatCurrency: (value: number) => string
}) {
  return (
    <ul className={cn('border-t', RULE)}>
      {rows.map(({ leg, current, stale, pnl, netPnl, legCharge, isClosed }) => (
        <li key={leg.id} className={cn('border-b px-4 py-2', RULE)}>
          <div className="flex items-center gap-2">
            <span
              className={cn(sideChipClass(leg.side), 'size-6')}
              title={leg.side === 'BUY' ? 'Buy' : 'Sell'}
            >
              {leg.side === 'BUY' ? 'B' : 'S'}
            </span>
            <span className="flex min-w-0 flex-1 flex-wrap items-baseline gap-x-1.5">
              <span className="font-mono text-sm font-medium [overflow-wrap:anywhere]">
                <span className="sr-only">Lots </span>
                <span className="tabular-nums">{leg.lots}×</span>{' '}
                {leg.segment === 'OPTION' ? `${leg.strike}${leg.optionType}` : 'FUT'}
              </span>
              <span className="font-mono text-xs text-text-3 tabular-nums">{leg.expiry}</span>
              {isClosed && (
                <span className="rounded-sm bg-raised px-1 text-xs leading-4 text-text-2">
                  Closed
                </span>
              )}
            </span>
            <span className="shrink-0 text-right text-sm whitespace-nowrap">
              <PnlCell value={pnl} formatCurrency={formatCurrency} />
            </span>
          </div>
          <div className="flex flex-wrap gap-x-4 pt-1 pl-8 text-xs text-text-3">
            <span className="whitespace-nowrap">
              Entry{' '}
              <span className="font-mono text-foreground tabular-nums">
                {formatCurrency(leg.price)}
              </span>
            </span>
            <span className="whitespace-nowrap text-foreground">
              <span className="text-text-3">Current </span>
              <PriceCell
                value={current}
                stale={stale}
                isClosed={isClosed}
                formatCurrency={formatCurrency}
              />
            </span>
            <span className="whitespace-nowrap">
              Exit{' '}
              {isClosed ? (
                <span className="font-mono text-foreground tabular-nums">
                  {formatCurrency(leg.exitPrice ?? 0)}
                </span>
              ) : (
                <span className="font-mono">--</span>
              )}
            </span>
            {legCharge > 0 && (
              <span className="whitespace-nowrap">
                Net <PnlCell value={netPnl} formatCurrency={formatCurrency} />
              </span>
            )}
          </div>
        </li>
      ))}
      <li className="flex items-center justify-between gap-3 bg-raised px-4 py-2">
        <span className={MICRO_LABEL}>{totalLabel}</span>
        <span className="text-sm whitespace-nowrap">
          <PnlCell value={total} formatCurrency={formatCurrency} />
        </span>
      </li>
      {chargeLines.map((line) => (
        <li
          key={line.label}
          className="flex items-center justify-between gap-3 bg-raised px-4 py-2"
        >
          <span className={MICRO_LABEL}>{line.label}</span>
          <span className="text-sm whitespace-nowrap" data-testid={line.testId}>
            <ChargeValue line={line} formatCurrency={formatCurrency} />
          </span>
        </li>
      ))}
    </ul>
  )
}

export function PnLTab({
  legs,
  fnoExchange,
  fallbackPrices,
  fallbackStale,
  formatCurrency,
  planCharges = null,
  perLegChargesMap,
}: PnLTabProps) {
  // Only active (user-included) legs are considered "open" for this tab.
  // Excluded legs don't appear in the table, don't contribute to the total,
  // and don't consume a WebSocket subscription.
  const openLegs = useMemo(
    () => legs.filter((l) => l.active && !isLegClosed(l) && l.symbol),
    [legs]
  )

  // Build the subscription list from open legs only. Deduplicated on
  // (exchange, symbol). The memo ensures:
  //   • adding a new leg subscribes its symbol,
  //   • excluding a leg (uncheck) unsubscribes its symbol,
  //   • setting an exitPrice on a leg unsubscribes its symbol,
  //   • deleting a leg unsubscribes its symbol,
  //   • when no open legs remain, the hook is disabled and no WS traffic
  //     flows for this page (MarketDataManager ref-counts, so shared
  //     subscriptions elsewhere are unaffected).
  const legSubscriptions = useMemo(() => {
    const seen = new Set<string>()
    const out: Array<{ symbol: string; exchange: string }> = []
    for (const leg of openLegs) {
      const key = `${fnoExchange}:${leg.symbol}`
      if (seen.has(key)) continue
      seen.add(key)
      out.push({ symbol: leg.symbol, exchange: fnoExchange })
    }
    return out
  }, [openLegs, fnoExchange])

  const {
    data: marketData,
    isConnected,
    isPaused,
    isFallbackMode,
  } = useMarketData({
    symbols: legSubscriptions,
    mode: 'LTP',
    enabled: legSubscriptions.length > 0,
  })

  // Rows to display: included legs only. Closed legs stay (so user can see
  // their realised P&L) until they're explicitly excluded via the Positions
  // panel checkbox. Excluded legs disappear entirely.
  //
  // Price resolution per row:
  //   1) Live WebSocket LTP (true real-time),
  //   2) Option-chain snapshot (fallback until first tick),
  // With none of these the leg is unpriced and says so.
  // Closed legs don't need a current price — realised P&L is computed
  // directly from exitPrice vs entry.
  const rows = useMemo((): PnlRow[] => {
    return legs
      .filter((leg) => leg.active)
      .map((leg) => {
        const isClosed = isLegClosed(leg)
        let current: number | undefined
        let stale = false
        if (!isClosed && leg.symbol) {
          const ws = marketData.get(`${fnoExchange}:${leg.symbol}`)
          if (ws?.data?.ltp !== undefined && ws.data.ltp > 0) {
            current = ws.data.ltp
            stale = !!ws.data.stale
          } else if (fallbackPrices[leg.id] !== undefined) {
            current = fallbackPrices[leg.id]
            stale = fallbackStale?.has(leg.id) ?? false
          }
          // A zero is a contract that has not traded, not a price of nothing.
          if (current !== undefined && !(current > 0)) current = undefined
        }
        const qty = leg.lots * leg.lotSize
        const sign = leg.side === 'BUY' ? 1 : -1
        const effective = isClosed ? leg.exitPrice : current
        const pnl =
          effective === undefined || (!isClosed && !(leg.price > 0))
            ? null
            : sign * (effective - leg.price) * qty
        // Per-leg charges net only out the *fixed-cost* contribution of one
        // leg's entry charges. Symmetric with `computeChargeOffset` in
        // strategyMath.ts — we sum active, non-excluded legs here because
        // the table only renders `leg.active` rows.
        const legCharge = perLegChargesMap?.[leg.id] ?? 0
        const netPnl = pnl === null ? null : pnl - legCharge
        return { leg, current, stale, pnl, netPnl, legCharge, isClosed }
      })
  }, [legs, marketData, fnoExchange, fallbackPrices, fallbackStale, perLegChargesMap])

  const total = useMemo(() => rows.reduce((acc, r) => acc + (r.pnl ?? 0), 0), [rows])
  const unpriced = rows.filter((r) => r.pnl === null).length
  const totalLabel =
    unpriced > 0
      ? `Total P&L, without ${unpriced} unpriced ${unpriced === 1 ? 'leg' : 'legs'}`
      : 'Total P&L'
  // Sum of per-leg charges for legs rendered in the table. `perLegCharge`
  // is 0 for any leg not present in the map, so missing IDs vanish cleanly.
  const totalPerLegCharges = useMemo(() => rows.reduce((acc, r) => acc + r.legCharge, 0), [rows])
  const totalAfterPerLegCharges = total - totalPerLegCharges
  const entryCharges =
    (planCharges?.total?.total_charges ?? 0) + (planCharges?.closed?.total_charges ?? 0)
  const chargeCur = chargeCurrencySymbol(planCharges?.currency)
  const netAfterCharges = total - entryCharges
  const chargeLines: ChargeLine[] = []
  if (totalPerLegCharges > 0) {
    chargeLines.push(
      {
        label: 'Less: per-leg charges',
        value: totalPerLegCharges,
        isCharge: true,
        symbol: chargeCur,
        testId: 'pnl-net-footer-charges',
      },
      {
        label: 'Total P&L (after per-leg chg.)',
        value: totalAfterPerLegCharges,
        testId: 'pnl-net-footer-total',
      }
    )
  }
  if (entryCharges > 0) {
    chargeLines.push(
      {
        label: planCharges?.closed ? 'Entry charges, and exit of closed legs' : 'Entry charges',
        value: entryCharges,
        isCharge: true,
        symbol: chargeCur,
      },
      { label: 'Net P&L (after entry chg.)', value: netAfterCharges }
    )
  }
  const openCount = rows.filter((r) => !r.isClosed).length
  const closedCount = rows.filter((r) => r.isClosed).length
  const excludedCount = legs.length - rows.length
  const hasOpen = openCount > 0
  // Below 768 the seven columns do not fit, so each leg reads as two lines.
  const phone = useMediaQuery(PHONE_QUERY)
  const emptyMessage =
    legs.length === 0
      ? 'No legs yet.'
      : 'All legs are excluded. Re-include at least one from the Positions panel.'

  const streamingState: 'streaming' | 'paused' | 'fallback' | 'connecting' | 'idle' = !hasOpen
    ? 'idle'
    : isConnected
      ? 'streaming'
      : isPaused
        ? 'paused'
        : isFallbackMode
          ? 'fallback'
          : 'connecting'

  return (
    <div className="min-w-0">
      {/* Header: live streaming status */}
      <div className="flex min-h-10 items-center justify-between gap-2 px-4 py-1.5">
        <div className="flex items-center gap-2.5">
          <span className="text-sm leading-5 font-semibold text-foreground">Live P&amp;L</span>
          {streamingState === 'streaming' && (
            <span className={FEED_TAG}>
              <span aria-hidden="true" className="size-1.5 rounded-full bg-profit" />
              Streaming
            </span>
          )}
          {streamingState === 'paused' && (
            <span className={FEED_TAG}>
              <span aria-hidden="true" className="size-1.5 rounded-full bg-warning" />
              Paused
            </span>
          )}
          {streamingState === 'fallback' && (
            <span className={FEED_TAG}>
              <span aria-hidden="true" className="size-1.5 rounded-full bg-text-3" />
              Polling
            </span>
          )}
          {streamingState === 'connecting' && (
            <span className={FEED_TAG}>
              <span aria-hidden="true" className="size-1.5 animate-pulse rounded-full bg-text-3" />
              Connecting
            </span>
          )}
          {streamingState === 'idle' && (
            <span className={FEED_TAG}>
              <span aria-hidden="true" className="size-1.5 rounded-full border border-edge" />
              Idle
            </span>
          )}
        </div>
        <span className="font-mono text-xs text-text-3 tabular-nums">
          {openCount} open · {closedCount} closed
          {excludedCount > 0 && ` · ${excludedCount} excluded`}
        </span>
      </div>

      {/* Below 768 the seven columns do not fit, so the phone list replaces the table. */}
      {phone ? (
        rows.length === 0 ? (
          <p className="px-4 py-8 text-center text-sm text-text-2">{emptyMessage}</p>
        ) : (
          <PnlPhoneList
            rows={rows}
            total={total}
            totalLabel={totalLabel}
            chargeLines={chargeLines}
            formatCurrency={formatCurrency}
          />
        )
      ) : (
        <>
          {/* table-fixed + explicit column widths prevent layout jitter when
          streaming ticks change the character-length of Current/P&L cells
          (e.g. 29.20 → 29.5 → 129.00). Each numeric column reserves
          enough space for realistic maximum values and right-aligns content
          within; the Position column is the only fluid one. */}
          <Table className="min-w-[540px] table-fixed">
            <TableHeader>
              <TableRow className="hover:bg-transparent">
                <TableHead className={cn(HEAD, 'w-16 text-center')}>Action</TableHead>
                <TableHead className={cn(HEAD, 'w-11 text-right')}>Lots</TableHead>
                <TableHead className={HEAD}>Position</TableHead>
                <TableHead className={cn(HEAD, 'w-20 text-right')}>Entry</TableHead>
                <TableHead className={cn(HEAD, 'w-20 text-right')}>Current</TableHead>
                <TableHead className={cn(HEAD, 'w-20 text-right')}>Exit</TableHead>
                <TableHead className={cn(HEAD, 'w-28 pr-4 text-right')}>P&amp;L</TableHead>
                {perLegChargesMap && (
                  <TableHead className={cn(HEAD, 'w-28 pr-4 text-right')}>Net</TableHead>
                )}
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.length === 0 && (
                <TableRow>
                  <TableCell
                    colSpan={perLegChargesMap ? 8 : 7}
                    className="py-8 text-center text-sm text-text-2"
                  >
                    {emptyMessage}
                  </TableCell>
                </TableRow>
              )}
              {rows.map(({ leg, current, stale, pnl, netPnl, isClosed }) => (
                <TableRow
                  key={leg.id}
                  data-testid={perLegChargesMap ? 'pnl-net-row' : undefined}
                  className={cn(!leg.active && 'opacity-50')}
                >
                  <TableCell className="text-center">
                    <span
                      className={cn(sideChipClass(leg.side), 'size-6')}
                      title={leg.side === 'BUY' ? 'Buy' : 'Sell'}
                    >
                      {leg.side === 'BUY' ? 'B' : 'S'}
                    </span>
                  </TableCell>
                  <TableCell className="text-right font-mono text-sm tabular-nums">
                    {leg.lots}
                  </TableCell>
                  <TableCell className="min-w-0 text-sm">
                    {/* Two lines in a narrow column: the contract, then its expiry and state. */}
                    <span className="flex min-w-0 flex-col gap-0.5">
                      <span className="font-mono font-medium [overflow-wrap:anywhere]">
                        {leg.segment === 'OPTION' ? `${leg.strike}${leg.optionType}` : 'FUT'}
                      </span>
                      <span className="flex min-w-0 items-center gap-1.5">
                        <span className="font-mono text-xs text-text-3 tabular-nums">
                          {leg.expiry}
                        </span>
                        {isClosed && (
                          <span className="rounded-sm bg-raised px-1 text-xs leading-4 text-text-2">
                            Closed
                          </span>
                        )}
                      </span>
                    </span>
                  </TableCell>
                  <TableCell className="text-right font-mono text-sm whitespace-nowrap tabular-nums">
                    {formatCurrency(leg.price)}
                  </TableCell>
                  <TableCell className="text-right text-sm whitespace-nowrap">
                    <PriceCell
                      value={current}
                      stale={stale}
                      isClosed={isClosed}
                      formatCurrency={formatCurrency}
                    />
                  </TableCell>
                  <TableCell className="text-right font-mono text-sm whitespace-nowrap tabular-nums">
                    {isClosed ? (
                      <span>{formatCurrency(leg.exitPrice ?? 0)}</span>
                    ) : (
                      <span className="text-text-3">--</span>
                    )}
                  </TableCell>
                  <TableCell className="pr-4 text-right text-sm whitespace-nowrap">
                    <PnlCell value={pnl} formatCurrency={formatCurrency} />
                  </TableCell>
                  {perLegChargesMap && (
                    <TableCell
                      className="pr-4 text-right text-sm whitespace-nowrap"
                      data-testid="pnl-net"
                    >
                      <PnlCell value={netPnl} formatCurrency={formatCurrency} />
                    </TableCell>
                  )}
                </TableRow>
              ))}
            </TableBody>
            {rows.length > 0 && (
              <TableFooter>
                <TableRow>
                  <TableCell
                    colSpan={6}
                    className="pl-4 text-xs leading-4 font-medium tracking-[0.06em] text-text-3 uppercase"
                  >
                    {totalLabel}
                  </TableCell>
                  <TableCell className="pr-4 text-right text-sm whitespace-nowrap">
                    <PnlCell value={total} formatCurrency={formatCurrency} />
                  </TableCell>
                  {perLegChargesMap && <TableCell />}
                </TableRow>
                {chargeLines.map((line) => (
                  <TableRow key={line.label}>
                    <TableCell
                      colSpan={6}
                      className="pl-4 text-xs leading-4 font-medium tracking-[0.06em] text-text-3 uppercase"
                    >
                      {line.label}
                    </TableCell>
                    <TableCell
                      className="pr-4 text-right text-sm whitespace-nowrap"
                      data-testid={line.testId}
                    >
                      <ChargeValue line={line} formatCurrency={formatCurrency} />
                    </TableCell>
                    {perLegChargesMap && <TableCell />}
                  </TableRow>
                ))}
              </TableFooter>
            )}
          </Table>
        </>
      )}
    </div>
  )
}
