import { CheckCircle2, ChevronLeft, ChevronRight, Loader2, ShieldCheck, Wallet } from 'lucide-react'
import { useCallback, useEffect, useMemo, useState } from 'react'
import { apiClient } from '@/api/client'
import { type BasketOrderResult, tradingApi } from '@/api/trading'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { hasInvalidLimitPrice, rowFromLeg, useBasketSubmit } from '@/lib/basketExecution'
import { isLegClosed, isLegExecutable, type StrategyLeg } from '@/lib/strategyMath'
import { chargeCurrencySymbol } from '@/lib/tradeCharges'
import { cn } from '@/lib/utils'
import { type AppMode, useThemeStore } from '@/stores/themeStore'
import { showToast } from '@/utils/toast'

export interface PlanImplementationStep {
  step: number
  action: string
  description?: string
  mcp_tool?: string | null
  payload?: Record<string, unknown> | null
}

export interface StockPlanOrder {
  symbol: string
  exchange: string
  action: 'BUY' | 'SELL' | 'HOLD'
  quantity: number
  product?: string
  entry?: number | null
  target?: number | null
  stop?: number | null
}

export interface ExecutePlanWizardProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  legs: StrategyLeg[]
  exchange: string
  planName: string
  implementationSteps: PlanImplementationStep[]
  planKind?: 'options' | 'stock'
  stockOrder?: StockPlanOrder | null
  charges?: {
    total?: { total_charges?: number }
    net_debit_credit?: number
    round_trip_charges?: number
    currency?: string
  } | null
  netPnl?: {
    net_max_profit?: number | null
    net_max_loss?: number | null
  } | null
  apiKey: string
}

type WizardStep = 'preview' | 'margin' | 'funds' | 'confirm' | 'execute'

const OPTIONS_STEP_ORDER: WizardStep[] = ['preview', 'margin', 'confirm', 'execute']
const STOCK_STEP_ORDER: WizardStep[] = ['preview', 'funds', 'confirm', 'execute']

/** Hub implementation_steps use margin_check / execute_basket; wizard uses margin / execute. */
const HUB_ACTION_FOR_STEP: Record<WizardStep, string[]> = {
  preview: ['preview'],
  margin: ['margin', 'margin_check'],
  funds: ['funds'],
  confirm: ['confirm'],
  execute: ['execute', 'execute_basket'],
}

function detectPlanKind(steps: PlanImplementationStep[]): 'options' | 'stock' {
  if (steps.some((s) => s.action === 'funds')) return 'stock'
  return 'options'
}

export function ExecutePlanWizard({
  open,
  onOpenChange,
  legs,
  exchange,
  planName,
  implementationSteps,
  planKind: planKindProp,
  stockOrder,
  charges,
  netPnl,
  apiKey,
}: ExecutePlanWizardProps) {
  const planKind = planKindProp ?? detectPlanKind(implementationSteps)
  const stepOrder = planKind === 'stock' ? STOCK_STEP_ORDER : OPTIONS_STEP_ORDER

  const [idx, setIdx] = useState(0)
  const [marginRequired, setMarginRequired] = useState<number | null>(null)
  const [marginIsEstimate, setMarginIsEstimate] = useState(false)
  const [marginLoading, setMarginLoading] = useState(false)
  const [marginChecked, setMarginChecked] = useState(false)
  const [availableCash, setAvailableCash] = useState<number | null>(null)
  const [fundsLoading, setFundsLoading] = useState(false)
  const [fundsChecked, setFundsChecked] = useState(false)
  // The box is ticked for one mode: a mode change unticks it.
  const appMode = useThemeStore((s) => s.appMode)
  const [confirmedIn, setConfirmedIn] = useState<AppMode | null>(null)
  const confirmed = confirmedIn === appMode
  const [stockResults, setStockResults] = useState<BasketOrderResult[] | null>(null)
  const basket = useBasketSubmit()
  const resetBasket = basket.reset
  const submitting = basket.submitting
  const results = stockResults ?? basket.results

  const current = stepOrder[idx] ?? 'preview'

  const executePayload = useMemo(() => {
    const step = implementationSteps.find((s) => HUB_ACTION_FOR_STEP.execute.includes(s.action))
    return (step?.payload || null) as Record<string, unknown> | null
  }, [implementationSteps])

  // Same gate as ExecuteBasketDialog: only a leg whose exact contract was resolved
  // (symbol, lots, lot size, tick size) may reach the broker. A plan leg the hub
  // sent without a resolvable contract must BLOCK the order, never be dropped:
  // sending the remaining legs of a spread would leave a naked leg.
  const openLegs = useMemo(() => legs.filter((l) => l.active && !isLegClosed(l)), [legs])
  const activeLegs = useMemo(() => openLegs.filter(isLegExecutable), [openLegs])
  const unresolvedLegs = planKind === 'stock' ? 0 : openLegs.length - activeLegs.length

  // Hub plans execute as LIMIT at the tick-snapped touch price (D548). A leg with no
  // usable touch price blocks the order: it is never sent as MARKET instead.
  // The touch price is the leg's current market price, never the premium the plan was saved with.
  const touchLegs = useMemo(
    () => activeLegs.map((l) => (l.segment === 'OPTION' ? { ...l, price: l.marketPrice ?? 0 } : l)),
    [activeLegs]
  )
  const basketRows = useMemo(() => touchLegs.map(rowFromLeg), [touchLegs])
  const missingTouchPrice = planKind !== 'stock' && hasInvalidLimitPrice(basketRows, 'LIMIT')

  // What handleExecute sends: the legs as LIMIT, a stock order as the plan says (MARKET by default).
  const priceNote =
    planKind === 'stock'
      ? `${String(executePayload?.pricetype || 'MARKET')} order`
      : 'LIMIT at the touch price'

  const orderNotional = useMemo(() => {
    if (planKind !== 'stock' || !stockOrder) return null
    const px = stockOrder.entry ?? 0
    return px > 0 ? px * stockOrder.quantity : null
  }, [planKind, stockOrder])

  // A fresh open (or another plan) starts over. The wizard's own state is reset while rendering, so
  // no frame shows the last run; the basket's send lock holds refs, so it is reset in an effect.
  const openFor = open ? `${planKind}:${planName}` : null
  const [shownFor, setShownFor] = useState(openFor)
  if (openFor !== shownFor) {
    setShownFor(openFor)
    if (openFor !== null) {
      setIdx(0)
      setMarginRequired(null)
      setMarginChecked(false)
      setAvailableCash(null)
      setFundsChecked(false)
      setConfirmedIn(null)
      setStockResults(null)
    }
  }

  useEffect(() => {
    if (openFor !== null) resetBasket()
  }, [openFor, resetBasket])

  // The margin question is contracts and quantities only. Held as one string, so a live price tick (which
  // hands the wizard a new legs array several times a second) does not ask the broker again.
  const marginPositions = JSON.stringify(
    activeLegs.map((l) => ({
      exchange,
      symbol: l.symbol,
      action: l.side,
      quantity: String(l.lots * l.lotSize),
      product: 'NRML',
      pricetype: 'MARKET',
      price: '0',
    }))
  )

  const fetchMargin = useCallback(async () => {
    const positions = JSON.parse(marginPositions) as unknown[]
    if (!apiKey || positions.length === 0) {
      setMarginChecked(true)
      return
    }
    setMarginLoading(true)
    try {
      const res = await apiClient.post<{
        status: string
        data?: { total_margin_required?: number; estimate?: boolean }
      }>('/margin', { apikey: apiKey, positions })
      const total = res.data?.data?.total_margin_required
      // A new basket never needs none: 0 is a figure the broker did not give.
      setMarginRequired(typeof total === 'number' && total > 0 ? total : null)
      setMarginIsEstimate(res.data?.data?.estimate === true)
    } catch {
      setMarginRequired(null)
      showToast.error('Margin check failed — you may proceed after reviewing legs manually')
    } finally {
      setMarginLoading(false)
      setMarginChecked(true)
    }
  }, [apiKey, marginPositions])

  const fetchFunds = useCallback(async () => {
    if (!apiKey) {
      setFundsChecked(true)
      return
    }
    setFundsLoading(true)
    try {
      const res = await tradingApi.getFunds(apiKey)
      const cash = res.data?.availablecash
      setAvailableCash(typeof cash === 'number' ? cash : null)
    } catch {
      setAvailableCash(null)
      showToast.error('Funds check failed — verify cash in broker app before proceeding')
    } finally {
      setFundsLoading(false)
      setFundsChecked(true)
    }
  }, [apiKey])

  useEffect(() => {
    if (!open || current !== 'margin') return
    void fetchMargin()
  }, [open, current, fetchMargin])

  useEffect(() => {
    if (!open || current !== 'funds') return
    void fetchFunds()
  }, [open, current, fetchFunds])

  const executeBasket = async () => {
    if (!apiKey || unresolvedLegs > 0 || activeLegs.length === 0 || missingTouchPrice) return
    const outcome = await basket.submit(apiKey, planName, basketRows, exchange, 'LIMIT', 'NRML')
    if (outcome) setIdx(stepOrder.length - 1)
  }

  const executeStockOrder = async () => {
    if (!apiKey || !stockOrder) return
    if (stockOrder.action === 'HOLD') {
      showToast.error('Recommended action is HOLD — no order to place')
      return
    }
    const payload = executePayload ?? {}
    const action = (payload.action as 'BUY' | 'SELL') || stockOrder.action
    const res = await basket.sendOnce(
      () =>
        tradingApi.placeOrder({
          apikey: apiKey,
          strategy: planName,
          exchange: String(payload.exchange || stockOrder.exchange || 'NSE'),
          symbol: String(payload.symbol || stockOrder.symbol),
          action,
          quantity: Number(payload.quantity ?? stockOrder.quantity),
          product: (payload.product as 'CNC' | 'MIS' | 'NRML') || 'CNC',
          pricetype: (payload.pricetype as 'MARKET' | 'LIMIT') || 'MARKET',
        }),
      'Order failed'
    )
    if (!res) return
    if (res.status !== 'success') {
      showToast.error(res.message || 'Order failed')
      setStockResults([
        {
          symbol: stockOrder.symbol,
          status: 'error',
          message: res.message || 'Order rejected',
        },
      ])
      setIdx(stepOrder.length - 1)
      return
    }
    setStockResults([
      {
        symbol: stockOrder.symbol,
        status: 'success',
        // placeorder answers with the orderid at the top level.
        message: res.orderid ? `Order ${res.orderid}` : 'Order placed',
      },
    ])
    showToast.success('Stock order submitted')
    setIdx(stepOrder.length - 1)
  }

  const canNext =
    current === 'preview' ||
    (current === 'margin' && marginChecked && !marginLoading) ||
    (current === 'funds' && fundsChecked && !fundsLoading) ||
    (current === 'confirm' &&
      confirmed &&
      !basket.sent &&
      unresolvedLegs === 0 &&
      !missingTouchPrice &&
      (planKind === 'stock' || activeLegs.length > 0)) ||
    current === 'execute'

  const goNext = () => {
    if (current === 'confirm' && idx === stepOrder.indexOf('confirm')) {
      if (planKind === 'stock') {
        void executeStockOrder()
      } else {
        void executeBasket()
      }
      return
    }
    if (idx < stepOrder.length - 1) setIdx(idx + 1)
  }

  const goBack = () => {
    if (idx > 0) setIdx(idx - 1)
  }

  const stepMeta = implementationSteps.find((s) => HUB_ACTION_FOR_STEP[current].includes(s.action))

  const insufficientCash =
    planKind === 'stock' &&
    orderNotional !== null &&
    availableCash !== null &&
    stockOrder?.action === 'BUY' &&
    availableCash < orderNotional

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle>Execute trade plan — {planName.replace(/_/g, ' ')}</DialogTitle>
          <DialogDescription>
            Step {idx + 1} of {stepOrder.length}: {current.replace('_', ' ')}
            {stepMeta?.description ? ` — ${stepMeta.description}` : ''}
          </DialogDescription>
        </DialogHeader>

        <div className="space-y-4 text-sm">
          {current === 'preview' && planKind === 'stock' && stockOrder && (
            <>
              <div className="rounded-lg border bg-muted/30 p-3">
                <div className="font-semibold">Equity order</div>
                <ul className="mt-2 space-y-1 text-xs">
                  <li>
                    {stockOrder.action} {stockOrder.quantity}× {stockOrder.symbol} @ ₹
                    {stockOrder.entry ?? '—'} ({stockOrder.product ?? 'CNC'})
                  </li>
                  {stockOrder.target != null && <li>Target: ₹{stockOrder.target}</li>}
                  {stockOrder.stop != null && <li>Stop: ₹{stockOrder.stop}</li>}
                </ul>
              </div>
              {charges && (
                <div className="grid grid-cols-2 gap-2 text-xs">
                  <span>
                    Entry charges: {chargeCurrencySymbol(charges.currency)}
                    {charges.total?.total_charges ?? '—'}
                  </span>
                </div>
              )}
            </>
          )}

          {current === 'preview' && planKind === 'options' && (
            <>
              <div className="rounded-lg border bg-muted/30 p-3">
                <div className="font-semibold">Legs ({activeLegs.length})</div>
                <ul className="mt-2 space-y-1 text-xs">
                  {touchLegs.map((l) => (
                    <li key={l.id}>
                      {l.side} {l.lots}×{l.lotSize} {l.symbol} @ ₹{l.price || 'no current price'}
                    </li>
                  ))}
                </ul>
              </div>
              {unresolvedLegs > 0 && (
                <div className="rounded-lg border border-rose-500/40 bg-rose-500/5 p-3 text-xs text-rose-600">
                  {unresolvedLegs} leg(s) have no resolved contract yet, so this plan cannot be
                  executed. Wait for contract resolution or fix the legs in the builder.
                </div>
              )}
              {missingTouchPrice && (
                <div className="rounded-lg border border-rose-500/40 bg-rose-500/5 p-3 text-xs text-rose-600">
                  A leg has no valid touch price, so this plan cannot be executed as LIMIT. Refresh
                  the quotes or fix the legs in the builder.
                </div>
              )}
              {charges && (
                <div className="grid grid-cols-2 gap-2 text-xs">
                  <span>
                    Entry charges: {chargeCurrencySymbol(charges.currency)}
                    {charges.total?.total_charges ?? '—'}
                  </span>
                  <span>
                    Net debit/credit: {chargeCurrencySymbol(charges.currency)}
                    {charges.net_debit_credit ?? '—'}
                  </span>
                  <span>
                    Round-trip: {chargeCurrencySymbol(charges.currency)}
                    {charges.round_trip_charges ?? '—'}
                  </span>
                  {netPnl && (
                    <>
                      <span>Net max profit: ₹{netPnl.net_max_profit ?? '—'}</span>
                      <span>Net max loss: ₹{netPnl.net_max_loss ?? '—'}</span>
                    </>
                  )}
                </div>
              )}
            </>
          )}

          {current === 'margin' && (
            <div className="flex items-center gap-3 rounded-lg border p-4">
              <ShieldCheck className="h-8 w-8 text-violet-500" />
              <div>
                <div className="font-semibold">
                  {marginIsEstimate ? 'Margin (paper simulator estimate)' : 'Margin required'}
                </div>
                {marginLoading ? (
                  <div className="flex items-center gap-2 text-muted-foreground">
                    <Loader2 className="h-4 w-4 animate-spin" /> Checking…
                  </div>
                ) : marginRequired !== null ? (
                  <div className="text-lg font-bold tabular-nums">
                    ₹{marginRequired.toLocaleString('en-IN')}
                  </div>
                ) : (
                  <div className="text-sm text-muted-foreground">
                    Unavailable — verify margin in broker app before proceeding
                  </div>
                )}
              </div>
            </div>
          )}

          {current === 'funds' && (
            <div className="flex items-center gap-3 rounded-lg border p-4">
              <Wallet className="h-8 w-8 text-emerald-500" />
              <div>
                <div className="font-semibold">Available cash</div>
                {fundsLoading ? (
                  <div className="flex items-center gap-2 text-muted-foreground">
                    <Loader2 className="h-4 w-4 animate-spin" /> Checking…
                  </div>
                ) : availableCash !== null ? (
                  <div className="text-lg font-bold tabular-nums">
                    ₹{availableCash.toLocaleString('en-IN')}
                  </div>
                ) : (
                  <div className="text-sm text-muted-foreground">
                    Unavailable — verify funds in broker app before proceeding
                  </div>
                )}
                {orderNotional !== null && stockOrder?.action === 'BUY' && (
                  <div
                    className={cn(
                      'mt-1 text-xs tabular-nums',
                      insufficientCash ? 'text-rose-600' : 'text-muted-foreground'
                    )}
                  >
                    Est. order value: ₹{orderNotional.toLocaleString('en-IN')}
                    {insufficientCash ? ' — may exceed available cash' : ''}
                  </div>
                )}
              </div>
            </div>
          )}

          {current === 'confirm' && (
            <label className="flex cursor-pointer items-start gap-3 rounded-lg border border-amber-500/40 bg-amber-500/5 p-4">
              <input
                type="checkbox"
                checked={confirmed}
                onChange={(e) => setConfirmedIn(e.target.checked ? appMode : null)}
                className="mt-1"
              />
              <span>
                I confirm {appMode === 'analyzer' ? 'paper' : 'live'} execution of{' '}
                <strong>{planName.replace(/_/g, ' ')}</strong>
                {planKind === 'stock' && stockOrder
                  ? ` — ${stockOrder.action} ${stockOrder.quantity} ${stockOrder.symbol} on ${stockOrder.exchange}`
                  : ` with ${activeLegs.length} legs on ${exchange}`}
                .{' '}
                {appMode === 'analyzer'
                  ? 'Analyze mode: no real orders'
                  : 'I understand this places real orders'}{' '}
                ({priceNote}).
              </span>
            </label>
          )}

          {basket.notice && (
            <div
              role="alert"
              className="rounded-lg border border-rose-500/40 bg-rose-500/5 p-3 text-xs text-rose-600"
            >
              {basket.notice}
            </div>
          )}

          {current === 'execute' && results && (
            <div className="space-y-2">
              {planKind !== 'stock' && basket.unfilled.length > 0 && (
                <div
                  role="alert"
                  className="rounded-lg border border-rose-500/40 bg-rose-500/5 p-3 text-xs text-rose-600"
                >
                  Partial basket: {basket.unfilled.join(', ')} not placed. Any other leg may be
                  working or filled, so a spread can be left with a naked leg. Review the order book
                  and close it if needed.
                </div>
              )}
              {results.map((r, i) => (
                <div
                  // react-doctor-disable-next-line react-doctor/no-array-index-as-key -- one send's replies are set once in send order, rows hold no state, and two legs can share a symbol
                  key={i}
                  className={cn(
                    'flex items-center gap-2 rounded border px-3 py-2 text-xs',
                    r.status === 'success' ? 'border-emerald-500/30' : 'border-rose-500/30'
                  )}
                >
                  {r.status === 'success' ? (
                    <CheckCircle2 className="h-4 w-4 text-emerald-500" />
                  ) : (
                    <span className="text-rose-500">✕</span>
                  )}
                  <span>{r.symbol}</span>
                  <span className="text-muted-foreground">{r.message}</span>
                </div>
              ))}
            </div>
          )}
        </div>

        <DialogFooter className="gap-2 sm:justify-between">
          <Button
            variant="outline"
            onClick={goBack}
            disabled={idx === 0 || submitting || !!results}
          >
            <ChevronLeft className="mr-1 h-4 w-4" /> Back
          </Button>
          {current !== 'execute' || !results ? (
            <Button onClick={goNext} disabled={!canNext || submitting}>
              {current === 'confirm' ? (
                submitting ? (
                  <>
                    <Loader2 className="mr-2 h-4 w-4 animate-spin" /> Placing…
                  </>
                ) : planKind === 'stock' ? (
                  'Place order'
                ) : (
                  'Place basket'
                )
              ) : (
                <>
                  Next <ChevronRight className="ml-1 h-4 w-4" />
                </>
              )}
            </Button>
          ) : (
            <Button onClick={() => onOpenChange(false)}>Done</Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
