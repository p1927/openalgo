import {
  AlertTriangle,
  ArrowLeft,
  Check,
  ChevronDown,
  ChevronUp,
  Info,
  RefreshCw,
  Settings,
  Trash2,
  X,
} from 'lucide-react'
import { Fragment, useCallback, useEffect, useEffectEvent, useRef, useState } from 'react'
import { Link } from 'react-router'
import { webClient } from '@/api/client'
import { SummaryStrip } from '@/components/books-b/BookParts'
import {
  MICRO,
  MISSING,
  PHONE_TOOL,
  RULE,
  SKELETON_REFLOW_ROW,
  sideVariant,
  TABLET_TOOL,
} from '@/components/books-b/bookStyles'
import { useSocketContext } from '@/components/socket/SocketProvider'
import { useKeepReconnecting } from '@/components/socket/useKeepReconnecting'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import { Badge } from '@/components/ui/badge'
import { Button, buttonVariants } from '@/components/ui/button'
import { Collapsible, CollapsibleContent } from '@/components/ui/collapsible'
import { SkeletonRows } from '@/components/ui/data-parts'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { Tabs, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { useMediaQuery } from '@/hooks/useMediaQuery'
import { usePendingIds } from '@/hooks/usePendingIds'
import { failedChange } from '@/lib/basketExecution'
import { PHONE_QUERY } from '@/lib/breakpoints'
import { cn } from '@/lib/utils'
import { useAlertStore } from '@/stores/alertStore'
import { refuseWhileServerLost, useOnServerRecovered, useServerLost } from '@/stores/serverStore'
import { showToast } from '@/utils/toast'

interface PendingOrder {
  id: number
  strategy: string
  api_type: string
  symbol: string
  exchange: string
  action: 'BUY' | 'SELL' | 'MULTI'
  quantity: number | string
  price: number | string
  price_type: string
  product_type: string
  status: 'pending' | 'approved' | 'rejected'
  created_at_ist: string
  raw_order_data: Record<string, unknown>
  /** What the broker said once the order was sent, e.g. open, complete, rejected. */
  broker_status?: string | null
  broker_order_id?: string | null
  /** Why it was rejected; on an approved row, which legs were not placed. */
  rejected_reason?: string | null
  /**
   * Seconds since the order was approved, measured by the server when this
   * list was read. Null while it is pending. Approval age alone cannot tell
   * whether a long split or basket send is still running.
   */
  approved_age_seconds?: number | null
}

/**
 * The broker_status of an approved order OpenAlgo has started sending and has
 * no broker answer recorded for (SUBMITTING in database/action_center_db.py).
 *
 * It is written just before the order goes to the broker and replaced by the
 * broker's answer as soon as there is one. A long-running split or basket send
 * can remain in this state for minutes; a crash can leave it there indefinitely.
 * Elapsed time cannot distinguish those cases, so the page never treats age as
 * proof that sending stopped.
 */
const SENDING_NOT_CONFIRMED = 'submitting'

/** broker_status of an approved row that needs no warning (submitting has its own). */
const SENT_STATUSES = new Set([
  'open',
  'complete',
  'trigger pending',
  'no_action',
  SENDING_NOT_CONFIRMED,
])

/**
 * When to show a longer-wait notice. This is a prompt to investigate an order
 * without a broker answer, not a deadline after which sending must have stopped.
 */
export const SEND_SETTLE_MS = 120_000

/** When this order's send began, on this page's clock, or null if unknown. */
function sendStartedAt(order: PendingOrder, readAt: number): number | null {
  const age = order.approved_age_seconds
  if (typeof age !== 'number' || !Number.isFinite(age)) return null
  return readAt - age * 1000
}

function isClaimed(order: PendingOrder): boolean {
  return order.status === 'approved' && order.broker_status === SENDING_NOT_CONFIRMED
}

/** An approved order in the initial sending window. */
function isSending(order: PendingOrder, readAt: number, now: number): boolean {
  const started = sendStartedAt(order, readAt)
  return isClaimed(order) && started !== null && now - started < SEND_SETTLE_MS
}

/** An approved order still lacking an answer after the initial window. */
function isSendNotConfirmed(order: PendingOrder, readAt: number, now: number): boolean {
  return isClaimed(order) && !isSending(order, readAt, now)
}

/** What an approved row says when the broker did not take all of it, or null. */
function sendProblem(order: PendingOrder): { badge: string; title: string } | null {
  if (order.status !== 'approved') return null
  if (order.broker_status === 'partial') {
    return { badge: 'Part placed', title: 'Only part of this order was placed' }
  }
  if (order.broker_status === 'no_orders') {
    return { badge: 'Not placed', title: 'Nothing of this order was placed' }
  }
  // Fork (Trade): refused at send time (kill switch or halt, an exit that no longer reduces, a
  // Sandbox/Live change), so nothing reached the broker.
  if (order.broker_status === 'blocked') {
    return { badge: 'Not placed', title: 'This order was not sent' }
  }
  if (order.broker_status === 'rejected') {
    return { badge: 'Check order book', title: 'This order was not confirmed as placed' }
  }
  if (order.broker_status === 'cancelled') {
    return { badge: 'Cancelled', title: 'The broker cancelled this order' }
  }
  // Fork (Trade): a word nobody knows is never shown as a clean approval.
  if (order.broker_status && !SENT_STATUSES.has(order.broker_status)) {
    return { badge: 'Status unclear', title: 'The broker status of this order is not known' }
  }
  return null
}

interface OrderStats {
  total_pending: number
  /** Approved and known to be placed. */
  total_approved: number
  /** Approved but not known to be (fully) placed. */
  total_unconfirmed: number
  total_rejected: number
  total_buy_orders: number
  total_sell_orders: number
}

interface ActionCenterResponse {
  status: string
  data: {
    orders: PendingOrder[]
    statistics: OrderStats
  }
}

/*
 * From 1280 a row is 48 high. Below 1280 an order is the same tr laid out in
 * lines. From 768: symbol, side and the tags, then quantity and price at the
 * right; then strategy and created, with the actions at the right. On a phone: symbol, side and
 * exchange, then quantity; type and product, then price; the strategy on its
 * own line; created, then the actions. The row's ::before ends the first line.
 */
const ROW =
  'xl:[&>td]:py-1 max-xl:flex max-xl:flex-wrap max-xl:items-center max-xl:gap-x-2 max-xl:gap-y-1.5 max-xl:px-3 max-xl:py-2.5 max-xl:[&>td]:p-0! max-xl:before:basis-full max-xl:before:order-[8] max-md:before:order-[5]'

// Row actions: 28 on desktop, 36 on a tablet and 44 on a phone.
const ROW_ACTION = 'md:max-xl:size-9 max-md:size-11 max-md:[&_svg:not([class*=size-])]:size-5'

const TAB = 'flex-none max-md:px-2'

/** The column's word in front of a figure once the header row is hidden. */
function ReflowLabel({ children }: { children: string }) {
  return <span className="text-text-2 font-sans text-xs xl:hidden">{children} </span>
}

/** The name of an icon-only row action, longer on a phone. */
function ActionName({ children }: { children: string }) {
  return (
    <>
      <span className="sr-only">{children}</span>
      <span className="sr-only md:hidden"> order</span>
    </>
  )
}

/** "Multiple" is a word the server writes for a basket; codes are mono. */
const isWord = (value: unknown) => String(value) === 'Multiple'
const codeFont = (value: unknown) => (isWord(value) ? undefined : 'font-mono')

/**
 * A split order's quantity reads "1000 (split: 250)"; the note goes under the
 * total in the table and beside it once the row is laid out in lines.
 */
function QuantityText({ value }: { value: number | string }) {
  const text = String(value)
  const at = text.indexOf(' (')
  if (at < 0) return <>{text}</>
  return (
    <>
      {text.slice(0, at)}
      <span className="text-text-2 font-sans text-xs xl:block"> {text.slice(at + 1)}</span>
    </>
  )
}

/**
 * The server sends "0" or "-" when no price was set (a MARKET order), shown
 * as --. Any other price keeps the server's own text.
 */
const priceText = (value: number | string) =>
  isWord(value) || Number(value) ? String(value) : MISSING

export default function ActionCenterPage() {
  // The phone width the band lays out for: it mounts Approve All in one place
  // per width, so keyboard and screen-reader order follow what is drawn.
  const phone = useMediaQuery(PHONE_QUERY)
  const [orders, setOrders] = useState<PendingOrder[]>([])
  const [stats, setStats] = useState<OrderStats>({
    total_pending: 0,
    total_approved: 0,
    total_unconfirmed: 0,
    total_rejected: 0,
    total_buy_orders: 0,
    total_sell_orders: 0,
  })
  const [isLoading, setIsLoading] = useState(true)
  const [isRefreshing, setIsRefreshing] = useState(false)
  // Why the last read failed: its rows and counts are then unknown, not none.
  const [loadError, setLoadError] = useState<string | null>(null)
  const [activeFilter, setActiveFilter] = useState<'pending' | 'approved' | 'rejected' | 'all'>(
    'pending'
  )
  const [expandedOrders, setExpandedOrders] = useState<Set<number>>(new Set())
  // When the list was read, and the clock the send states are judged by.
  const [readAt, setReadAt] = useState(() => Date.now())
  const [now, setNow] = useState(() => Date.now())

  // Confirmation dialogs
  const [orderToDelete, setOrderToDelete] = useState<PendingOrder | null>(null)
  const [isDeleting, setIsDeleting] = useState(false)
  const approving = usePendingIds<number>()
  const rejecting = usePendingIds<number>()
  const [isApprovingAll, setIsApprovingAll] = useState(false)
  // Approving sends an order: not from a list the server no longer answers for. Reject stays.
  const serverLost = useServerLost()

  // The app-wide Socket.IO connection, for realtime updates
  const { socket } = useSocketContext()
  const audioRef = useRef<HTMLAudioElement | null>(null)

  const fetchData = useCallback(async (): Promise<boolean> => {
    const failed = (message?: string) => {
      setLoadError(message || 'Failed to load action center data')
      showToast.error('Failed to load action center data', 'actionCenter')
      return false
    }
    try {
      // Always named, "all" included: the server reads a missing status as
      // pending, so All Orders used to list only the pending ones.
      const response = await webClient.get<ActionCenterResponse>(
        `/action-center/api/data?status=${activeFilter}`
      )

      if (response.data.status === 'success') {
        setLoadError(null)
        const read = Date.now()
        setReadAt(read)
        setNow(read)
        setOrders(Array.isArray(response.data.data.orders) ? response.data.data.orders : [])
        setStats(
          response.data.data.statistics || {
            total_pending: 0,
            total_approved: 0,
            total_unconfirmed: 0,
            total_rejected: 0,
            total_buy_orders: 0,
            total_sell_orders: 0,
          }
        )
        return true
      }
      return failed()
    } catch (error: unknown) {
      return failed(
        (error as { response?: { data?: { message?: string } } }).response?.data?.message
      )
    } finally {
      setIsLoading(false)
      setIsRefreshing(false)
    }
  }, [activeFilter])

  useEffect(() => {
    fetchData()
  }, [fetchData])
  useOnServerRecovered(fetchData)

  // A send may finish, which refreshes this page through pending_order_updated,
  // or outlive SEND_SETTLE_MS. Look again then and show the longer-wait notice
  // without assuming that the send stopped.
  useEffect(() => {
    let next: number | null = null
    for (const order of orders) {
      if (!isSending(order, readAt, now)) continue
      const started = sendStartedAt(order, readAt)
      if (started === null) continue
      const settles = started + SEND_SETTLE_MS
      if (next === null || settles < next) next = settles
    }
    if (next === null) return
    const timer = window.setTimeout(
      () => {
        setNow(Date.now())
        fetchData()
      },
      Math.max(0, next - Date.now()) + 50
    )
    return () => window.clearTimeout(timer)
  }, [orders, readAt, now, fetchData])

  // Alert sound for newly queued orders
  useEffect(() => {
    audioRef.current = new Audio(`${import.meta.env.BASE_URL}sounds/alert.mp3`)
    audioRef.current.preload = 'auto'
  }, [])

  // Realtime order updates, on the app-wide connection SocketProvider owns.
  // This page used to open a second connection of its own, which the server had
  // to keep waiting alongside the first for as long as the page was open.
  // The handlers refresh with the current filter without being attached again
  // each time the filter changes.
  const refreshOnEvent = useEffectEvent(fetchData)
  useEffect(() => {
    if (!socket) return

    // Listen for new pending orders (semi-auto mode)
    const onCreated = (data: { api_type: string; message: string }) => {
      const { shouldShowToast, shouldPlaySound } = useAlertStore.getState()

      // Play alert sound if enabled
      if (shouldPlaySound() && shouldShowToast('actionCenter') && audioRef.current) {
        audioRef.current.play().catch(() => {})
      }

      // Show toast notification (showToast handles category filtering)
      showToast.warning(`New Order Queued: ${data.message}`, 'actionCenter', {
        duration: 5000,
      })

      // Refresh data to show new order (always do this regardless of toast settings)
      refreshOnEvent()
    }

    // Listen for order updates (approved, rejected, deleted)
    const onUpdated = () => {
      // Refresh data
      refreshOnEvent()
    }

    socket.on('pending_order_created', onCreated)
    socket.on('pending_order_updated', onUpdated)

    // Remove only this page's handlers: the connection is shared with the rest
    // of the app and stays open.
    return () => {
      socket.off('pending_order_created', onCreated)
      socket.off('pending_order_updated', onUpdated)
    }
  }, [socket])

  // The connection this page used to own never stopped trying to reconnect, so
  // a trader waiting here for orders to approve got them again after a server
  // restart of any length. The shared connection gives up after five attempts;
  // keep it trying while this page is open.
  useKeepReconnecting(socket)

  const handleRefresh = async () => {
    setIsRefreshing(true)
    if (await fetchData()) showToast.success('Data refreshed', 'actionCenter')
  }

  const handleApprove = async (orderId: number) => {
    if (!approving.begin(orderId)) return
    try {
      refuseWhileServerLost()
      const response = await webClient.post<{ status: string; message: string }>(
        `/action-center/approve/${orderId}`,
        {}
      )

      if (response.data.status === 'success') {
        showToast.success(response.data.message || 'Order approved and sent', 'actionCenter')
        fetchData()
      } else if (response.data.status === 'warning') {
        showToast.warning(response.data.message, 'actionCenter')
        fetchData()
      } else {
        showToast.error(response.data.message || 'Failed to approve order', 'actionCenter')
      }
    } catch (error: unknown) {
      const err = error as { response?: { data?: { message?: string } } }
      showToast.error(
        failedChange(error, err.response?.data?.message, 'Failed to approve order'),
        'actionCenter'
      )
      fetchData()
    } finally {
      approving.end(orderId)
    }
  }

  const handleReject = async (orderId: number) => {
    if (!rejecting.begin(orderId)) return
    try {
      const response = await webClient.post<{ status: string; message: string }>(
        `/action-center/reject/${orderId}`,
        { reason: 'Rejected by user' }
      )

      if (response.data.status === 'success') {
        showToast.success('Order rejected', 'actionCenter')
        fetchData()
      } else {
        showToast.error(response.data.message || 'Failed to reject order', 'actionCenter')
      }
    } catch (error: unknown) {
      const err = error as { response?: { data?: { message?: string } } }
      showToast.error(
        failedChange(error, err.response?.data?.message, 'Failed to reject order'),
        'actionCenter'
      )
      fetchData()
    } finally {
      rejecting.end(orderId)
    }
  }

  const handleDelete = async () => {
    if (!orderToDelete) return

    setIsDeleting(true)
    try {
      const response = await webClient.delete<{ status: string; message: string }>(
        `/action-center/delete/${orderToDelete.id}`
      )

      if (response.data.status === 'success') {
        showToast.success('Order deleted', 'actionCenter')
        setOrderToDelete(null)
        fetchData()
      } else {
        showToast.error(response.data.message || 'Failed to delete order', 'actionCenter')
      }
    } catch (error: unknown) {
      const err = error as { response?: { data?: { message?: string } } }
      showToast.error(err.response?.data?.message || 'Failed to delete order', 'actionCenter')
    } finally {
      setIsDeleting(false)
    }
  }

  const handleApproveAll = async () => {
    setIsApprovingAll(true)
    try {
      refuseWhileServerLost()
      const response = await webClient.post<{ status: string; message: string }>(
        '/action-center/approve-all',
        {}
      )

      if (response.data.status === 'success') {
        showToast.success(response.data.message || 'All orders approved', 'actionCenter')
        fetchData()
      } else if (response.data.status === 'warning') {
        showToast.warning(response.data.message, 'actionCenter')
        fetchData()
      } else {
        showToast.error(response.data.message || 'Failed to approve all orders', 'actionCenter')
        // Every one failed, but each has left the queue: the list on screen is stale.
        fetchData()
      }
    } catch (error: unknown) {
      const err = error as { response?: { data?: { message?: string } } }
      showToast.error(
        failedChange(error, err.response?.data?.message, 'Failed to approve all orders'),
        'actionCenter'
      )
      fetchData()
    } finally {
      setIsApprovingAll(false)
    }
  }

  const toggleExpanded = (orderId: number) => {
    setExpandedOrders((prev) => {
      const newSet = new Set(prev)
      if (newSet.has(orderId)) {
        newSet.delete(orderId)
      } else {
        newSet.add(orderId)
      }
      return newSet
    })
  }

  const getRelativeTime = (istTimestamp: string): string => {
    if (!istTimestamp) return ''
    try {
      const orderTime = new Date(istTimestamp.replace(' IST', ''))
      const now = new Date()
      const diffMs = now.getTime() - orderTime.getTime()
      const diffMins = Math.floor(diffMs / 60000)

      if (diffMins < 1) return 'Just now'
      if (diffMins === 1) return '1 minute ago'
      if (diffMins < 60) return `${diffMins} minutes ago`

      const diffHours = Math.floor(diffMins / 60)
      if (diffHours === 1) return '1 hour ago'
      if (diffHours < 24) return `${diffHours} hours ago`

      const diffDays = Math.floor(diffHours / 24)
      if (diffDays === 1) return 'Yesterday'
      return `${diffDays} days ago`
    } catch {
      return ''
    }
  }

  // Until an answer, and after a failed read, the counts are unknown, not zero.
  const unknown = isLoading || loadError !== null
  const count = (value: number) => (unknown ? MISSING : value)
  const showApproveAll = activeFilter === 'pending' && !unknown && stats.total_pending > 0

  /*
   * From 768 Approve All sits on the band's first line, before Refresh; on a
   * phone it is a full-width row under the tabs. It mounts in
   * one place only, so keyboard and screen-reader order follow the screen.
   */
  const approveAll = (
    <div
      className={cn(
        'col-span-full row-start-3 flex items-center border-b border-line px-3 py-3 md:col-span-1 md:col-start-2 md:row-start-1 md:border-0 md:p-0 md:pl-4',
        RULE
      )}
    >
      {/* The page's one primary; full width on a phone. */}
      <Button
        className={cn('w-full max-md:h-11 md:w-auto', TABLET_TOOL)}
        onClick={handleApproveAll}
        disabled={isApprovingAll || serverLost}
      >
        {isApprovingAll ? <RefreshCw className="animate-spin" /> : <Check />}
        Approve All ({stats.total_pending})
      </Button>
    </div>
  )

  return (
    <div data-page-flush className="flex min-w-0 flex-col">
      {/* The top bar carries the title; the h1 stays for assistive technology. */}
      <h1 className="sr-only">Action Center</h1>

      {/* Filter Tabs, under the band. Changing tab reads that tab's orders. */}
      <Tabs
        value={activeFilter}
        onValueChange={(v) => setActiveFilter(v as typeof activeFilter)}
        className="gap-0"
      >
        {/*
         * From 768 the back link and description, Approve All, and Refresh
         * with Toggle Order Mode share the band, and the tabs take the next
         * line. On a phone Approve All is a full-width row under the tabs.
         * The DOM follows that order at each width.
         */}
        <div className="bg-surface grid grid-cols-[minmax(0,1fr)_auto] md:grid-cols-[minmax(0,1fr)_auto_auto]">
          <div
            aria-hidden="true"
            className={cn('col-span-full row-start-1 border-b border-line', RULE)}
          />
          <div
            aria-hidden="true"
            className={cn('col-span-full row-start-2 border-b border-line', RULE)}
          />
          <div className="col-start-1 row-start-1 flex min-h-14 min-w-0 items-center gap-1 pl-1.5 md:pl-2 xl:pl-3">
            <Button asChild variant="ghost" size="icon" className="shrink-0 max-md:size-11">
              <Link to="/dashboard" aria-label="Back to Dashboard">
                <ArrowLeft />
              </Link>
            </Button>
            <p className="text-text-2 min-w-0 text-sm leading-5">
              Review and manage pending orders
            </p>
          </div>

          {showApproveAll && !phone && approveAll}

          <div className="col-start-2 row-start-1 flex items-center gap-1 pr-1.5 md:col-start-3 md:gap-2 md:pr-3 md:pl-2 xl:pr-4">
            <Button
              variant="outline"
              className={cn(PHONE_TOOL, TABLET_TOOL)}
              onClick={handleRefresh}
              disabled={isRefreshing || isLoading}
            >
              <RefreshCw className={cn(isRefreshing && 'animate-spin')} />
              <span className="max-md:sr-only">Refresh</span>
            </Button>
            <Link to="/apikey">
              <Button variant="outline" className={cn(PHONE_TOOL, TABLET_TOOL)}>
                <Settings />
                <span className="max-md:sr-only">Toggle Order Mode</span>
              </Button>
            </Link>
          </div>

          <TabsList className="col-span-full row-start-2 h-11 border-transparent max-md:w-full max-md:overflow-x-auto md:h-10 md:pl-1 xl:pl-2">
            <TabsTrigger value="pending" disabled={isLoading} className={TAB}>
              Pending
              {!unknown && stats.total_pending > 0 && (
                // Warning, not alarm: it asks for attention and does not pulse.
                <Badge variant="count" className="bg-warning-soft text-warning">
                  {stats.total_pending}
                </Badge>
              )}
            </TabsTrigger>
            <TabsTrigger value="approved" disabled={isLoading} className={TAB}>
              Approved
              {!unknown && stats.total_approved > 0 && (
                <Badge variant="count">{stats.total_approved}</Badge>
              )}
              {!unknown && stats.total_unconfirmed > 0 && (
                <Badge variant="count" className="bg-warning-soft text-warning">
                  {stats.total_unconfirmed}
                  <span className="sr-only"> not confirmed</span>
                </Badge>
              )}
            </TabsTrigger>
            <TabsTrigger value="rejected" disabled={isLoading} className={TAB}>
              Rejected
              {!unknown && stats.total_rejected > 0 && (
                <Badge variant="count">{stats.total_rejected}</Badge>
              )}
            </TabsTrigger>
            <TabsTrigger value="all" disabled={isLoading} className={TAB}>
              All Orders
            </TabsTrigger>
          </TabsList>

          {showApproveAll && phone && approveAll}
        </div>
      </Tabs>

      {/* Stats Grid: every record, whatever the tab. */}
      <SummaryStrip
        columns="grid-cols-3"
        items={[
          {
            label: 'Pending Approval',
            value: count(stats.total_pending),
            warn: !unknown && stats.total_pending > 0,
          },
          { label: 'Buy Orders', value: count(stats.total_buy_orders) },
          { label: 'Sell Orders', value: count(stats.total_sell_orders) },
          { label: 'Approved', value: count(stats.total_approved) },
          {
            label: 'Not confirmed',
            value: count(stats.total_unconfirmed),
            warn: !unknown && stats.total_unconfirmed > 0,
          },
          { label: 'Rejected', value: count(stats.total_rejected) },
        ]}
      />

      {/* Orders Table */}
      <section aria-labelledby="action-center-orders">
        <div
          className={cn(
            'bg-surface flex h-10 items-center gap-2 border-b border-line px-3 xl:px-4',
            RULE
          )}
        >
          <h2 id="action-center-orders" className="text-sm leading-5 font-semibold">
            Orders
          </h2>
          {!unknown && <span className="text-text-2 text-xs">{orders.length} orders</span>}
        </div>
        <Table className="max-xl:block">
          {/* Below 1280 the header is hidden from sight only: each cell keeps its column name. */}
          <TableHeader className="max-xl:sr-only">
            <TableRow className="hover:bg-transparent">
              <TableHead className="w-[120px]">Strategy</TableHead>
              <TableHead className="2xl:w-32">Symbol</TableHead>
              <TableHead className="w-[88px]">Exchange</TableHead>
              <TableHead className="w-[72px]">Action</TableHead>
              <TableHead className="w-[120px] text-right">Quantity</TableHead>
              <TableHead className="w-20 text-right">Price</TableHead>
              <TableHead className="w-[88px]">Order Type</TableHead>
              <TableHead className="w-[72px]">Product</TableHead>
              <TableHead className="w-[184px]">Created</TableHead>
              <TableHead className="w-[176px]">Actions</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody className="max-xl:block">
            {isLoading ? (
              <SkeletonRows
                rows={6}
                rowClassName={cn(SKELETON_REFLOW_ROW, 'h-12 max-xl:block max-xl:h-auto')}
                blockClassName="h-3"
                widths={[
                  'w-20',
                  'w-24',
                  'w-10',
                  'w-9',
                  'w-10',
                  'w-10',
                  'w-14',
                  'w-9',
                  'w-36',
                  'w-24',
                ]}
              />
            ) : loadError ? (
              <TableRow className="hover:bg-transparent max-xl:block">
                <TableCell
                  colSpan={10}
                  className="py-10 text-center whitespace-normal max-xl:block"
                >
                  <p role="alert" className="text-loss text-sm leading-5 font-medium">
                    {loadError}
                  </p>
                  <p className="text-text-2 text-sm leading-5">
                    Orders may be waiting for approval. Press Refresh to read them again.
                  </p>
                </TableCell>
              </TableRow>
            ) : orders.length === 0 ? (
              <TableRow className="hover:bg-transparent max-xl:block">
                <TableCell
                  colSpan={10}
                  className="py-10 text-center whitespace-normal max-xl:block"
                >
                  <div className="space-y-1">
                    <p className="text-foreground text-sm leading-5 font-medium">No orders found</p>
                    <p className="text-text-2 text-sm leading-5">
                      Enable Semi-Auto mode in{' '}
                      <Link
                        to="/apikey"
                        className="text-foreground underline decoration-current/45 underline-offset-4 hover:decoration-current"
                      >
                        API Key settings
                      </Link>{' '}
                      to queue orders here
                    </p>
                  </div>
                </TableCell>
              </TableRow>
            ) : (
              orders.map((order) => {
                const problem = sendProblem(order)
                return (
                  <Fragment key={order.id}>
                    <TableRow className={ROW}>
                      <TableCell className="max-xl:order-[9] max-xl:flex max-xl:items-center max-xl:gap-2 max-md:basis-full">
                        <Badge variant="outline">{order.strategy}</Badge>
                        <div className="text-text-2 mt-0.5 text-xs leading-4 max-xl:mt-0">
                          {order.api_type}
                        </div>
                      </TableCell>
                      <TableCell className="font-mono font-medium max-xl:order-[1]">
                        {order.symbol}
                        {order.status === 'rejected' && order.rejected_reason && (
                          <p className="text-text-2 mt-1 max-w-xs font-sans text-xs whitespace-normal">
                            {order.rejected_reason}
                          </p>
                        )}
                        {typeof order.raw_order_data.warning === 'string' && (
                          <p className="mt-1 max-w-xs whitespace-normal text-xs text-amber-600 dark:text-amber-400">
                            {order.raw_order_data.warning}
                          </p>
                        )}
                      </TableCell>
                      <TableCell className="max-xl:order-[3]">
                        <Badge variant="secondary" className={codeFont(order.exchange)}>
                          {order.exchange}
                        </Badge>
                      </TableCell>
                      <TableCell className="max-xl:order-[2]">
                        <Badge
                          variant={sideVariant(order.action)}
                          className={codeFont(order.action)}
                        >
                          {order.action}
                        </Badge>
                      </TableCell>
                      <TableCell className="text-right font-mono tabular-nums max-xl:order-[6] max-xl:ml-auto max-md:order-[4]">
                        <ReflowLabel>Quantity</ReflowLabel>
                        <QuantityText value={order.quantity} />
                      </TableCell>
                      <TableCell
                        className={cn(
                          'text-right tabular-nums max-xl:order-[7] max-md:order-[8] max-md:ml-auto',
                          isWord(order.price) ? 'text-text-2' : 'font-mono'
                        )}
                      >
                        <ReflowLabel>Price</ReflowLabel>
                        {priceText(order.price)}
                      </TableCell>
                      <TableCell className="max-xl:order-[4] max-md:order-[6]">
                        <Badge variant="secondary" className={codeFont(order.price_type)}>
                          {order.price_type}
                        </Badge>
                      </TableCell>
                      <TableCell className="max-xl:order-[5] max-md:order-[7]">
                        <Badge variant="secondary" className={codeFont(order.product_type)}>
                          {order.product_type}
                        </Badge>
                      </TableCell>
                      <TableCell className="max-xl:order-[10] md:max-xl:flex md:max-xl:items-baseline md:max-xl:gap-2">
                        <div className="font-mono text-xs leading-4">{order.created_at_ist}</div>
                        <div className="text-text-2 text-xs">
                          {getRelativeTime(order.created_at_ist)}
                        </div>
                      </TableCell>
                      <TableCell className="max-xl:order-[11] max-xl:ml-auto">
                        <div className="flex items-center gap-1 max-xl:gap-2">
                          <Button
                            size="icon-sm"
                            variant="ghost"
                            className={ROW_ACTION}
                            onClick={() => toggleExpanded(order.id)}
                            aria-label={
                              expandedOrders.has(order.id)
                                ? 'Collapse order details'
                                : 'Expand order details'
                            }
                          >
                            {expandedOrders.has(order.id) ? <ChevronUp /> : <ChevronDown />}
                          </Button>

                          {isSending(order, readAt, now) && <Badge variant="info">Sending</Badge>}

                          {isSendNotConfirmed(order, readAt, now) && (
                            <Badge variant="warning">Status unclear</Badge>
                          )}

                          {problem && <Badge variant="warning">{problem.badge}</Badge>}

                          {/* Every decided row says which way: they share the All Orders tab. */}
                          {order.status === 'rejected' && (
                            <Badge variant="status-failed">Rejected</Badge>
                          )}
                          {order.status === 'approved' && !problem && !isClaimed(order) && (
                            <Badge variant="secondary">
                              {order.broker_status === 'no_action' ? 'No order needed' : 'Approved'}
                            </Badge>
                          )}

                          {/* The decisions sit together at the cell's right edge. */}
                          <div className="ml-auto flex items-center gap-1 pl-1 max-xl:gap-2">
                            {order.status === 'pending' ? (
                              <>
                                <Button
                                  size="icon-sm"
                                  variant="outline"
                                  className={ROW_ACTION}
                                  onClick={() => handleApprove(order.id)}
                                  disabled={approving.pending.has(order.id) || serverLost}
                                >
                                  {approving.pending.has(order.id) ? (
                                    <RefreshCw className="animate-spin" />
                                  ) : (
                                    <Check />
                                  )}
                                  <ActionName>Approve</ActionName>
                                </Button>
                                <Button
                                  size="icon-sm"
                                  variant="danger-outline"
                                  className={ROW_ACTION}
                                  onClick={() => handleReject(order.id)}
                                  disabled={rejecting.pending.has(order.id)}
                                >
                                  {rejecting.pending.has(order.id) ? (
                                    <RefreshCw className="animate-spin" />
                                  ) : (
                                    <X />
                                  )}
                                  <ActionName>Reject</ActionName>
                                </Button>
                              </>
                            ) : (
                              <Button
                                size="icon-sm"
                                variant="danger-outline"
                                className={ROW_ACTION}
                                onClick={() => setOrderToDelete(order)}
                              >
                                <Trash2 />
                                <ActionName>Delete</ActionName>
                              </Button>
                            )}
                          </div>
                        </div>
                      </TableCell>
                    </TableRow>

                    {problem && (
                      <TableRow className="hover:bg-transparent max-xl:block">
                        <TableCell
                          colSpan={10}
                          className="px-3 pt-0 pb-3 whitespace-normal max-xl:block xl:px-4"
                        >
                          <Alert variant="warning">
                            <AlertTriangle className="h-4 w-4" />
                            <AlertTitle>{problem.title}</AlertTitle>
                            <AlertDescription>
                              {order.rejected_reason ? `${order.rejected_reason}. ` : ''}
                              Check your broker's order book before placing it again.
                            </AlertDescription>
                          </Alert>
                        </TableCell>
                      </TableRow>
                    )}

                    {/* A long send may still be running or have been interrupted. */}
                    {isSendNotConfirmed(order, readAt, now) && (
                      <TableRow className="hover:bg-transparent max-xl:block">
                        <TableCell
                          colSpan={10}
                          className="px-3 pt-0 pb-3 whitespace-normal max-xl:block xl:px-4"
                        >
                          <Alert variant="warning">
                            <AlertTriangle className="h-4 w-4" />
                            <AlertTitle>This order may still be sending</AlertTitle>
                            <AlertDescription>
                              OpenAlgo has no broker answer recorded. A split or basket order can
                              take longer than two minutes. Sending may still be in progress, or an
                              interruption may have left its outcome unknown. Check your broker's
                              order book and refresh this page. Do not place this order again while
                              its status is unclear.
                            </AlertDescription>
                          </Alert>
                        </TableCell>
                      </TableRow>
                    )}

                    {/* Expanded Details Row */}
                    {expandedOrders.has(order.id) && (
                      <TableRow className="hover:bg-transparent max-xl:block">
                        <TableCell
                          colSpan={10}
                          className="bg-raised p-3 whitespace-normal max-xl:block xl:p-4"
                        >
                          <Collapsible open={true}>
                            <CollapsibleContent>
                              <div className="space-y-3">
                                <h4 className="text-sm leading-5 font-semibold">Order Details</h4>

                                {/* Order Type Specific Details */}
                                {order.api_type === 'basketorder' && order.raw_order_data.orders ? (
                                  <div className="space-y-3">
                                    <p className="text-text-2 text-xs">
                                      Basket Order with{' '}
                                      {Array.isArray(order.raw_order_data.orders)
                                        ? order.raw_order_data.orders.length
                                        : 0}{' '}
                                      orders
                                    </p>
                                    {Array.isArray(order.raw_order_data.orders) &&
                                      order.raw_order_data.orders.map(
                                        (basketOrder: Record<string, unknown>, idx: number) => (
                                          // react-doctor-disable-next-line react-doctor/no-array-index-as-key -- the basket's orders are shown in their stored order and labelled by position (Order 1, 2, ...), never reordered or edited here
                                          <div
                                            key={idx}
                                            className="bg-surface rounded-md border border-line p-3"
                                          >
                                            <div className="mb-2 flex items-center gap-2">
                                              <Badge variant="outline">Order {idx + 1}</Badge>
                                              <span className="font-mono font-medium">
                                                {String(basketOrder.symbol || '')}
                                              </span>
                                              <Badge
                                                variant={sideVariant(basketOrder.action)}
                                                className="font-mono"
                                              >
                                                {String(basketOrder.action || '')}
                                              </Badge>
                                            </div>
                                            <div className="grid grid-cols-2 gap-2 text-sm md:grid-cols-4">
                                              {Object.entries(basketOrder).map(([key, value]) => (
                                                <div key={key} className="min-w-0 break-all">
                                                  <span className="text-text-2 text-xs">
                                                    {key}:
                                                  </span>{' '}
                                                  <span className="font-mono font-medium">
                                                    {String(value)}
                                                  </span>
                                                </div>
                                              ))}
                                            </div>
                                          </div>
                                        )
                                      )}
                                  </div>
                                ) : (
                                  <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
                                    {Object.entries(order.raw_order_data).map(([key, value]) => (
                                      <div
                                        key={key}
                                        className={cn(
                                          'bg-surface min-w-0 rounded-md border border-line p-3',
                                          typeof value === 'object' && 'col-span-full'
                                        )}
                                      >
                                        <p className={MICRO}>{key}</p>
                                        <p
                                          className={cn(
                                            'pt-1 font-mono font-medium break-all',
                                            typeof value === 'object'
                                              ? 'text-xs leading-4 whitespace-pre-wrap'
                                              : 'text-sm leading-5'
                                          )}
                                        >
                                          {typeof value === 'object'
                                            ? JSON.stringify(value, null, 2)
                                            : String(value)}
                                        </p>
                                      </div>
                                    ))}
                                  </div>
                                )}
                              </div>
                            </CollapsibleContent>
                          </Collapsible>
                        </TableCell>
                      </TableRow>
                    )}
                  </Fragment>
                )
              })
            )}
          </TableBody>
        </Table>
      </section>

      {/* Info Alert: read once, so it sits after the work. */}
      <div className="p-3 xl:p-4">
        <Alert variant="info">
          <Info className="h-4 w-4" />
          <AlertTitle>OpenAlgo Action Center</AlertTitle>
          <AlertDescription>
            Centralized hub for managing semi-automated trading orders. When Semi-Auto mode is
            enabled in API Key settings, all incoming orders are queued here for manual approval
            before broker execution.
          </AlertDescription>
        </Alert>
      </div>

      {/* Delete Confirmation Dialog */}
      <AlertDialog open={!!orderToDelete} onOpenChange={() => setOrderToDelete(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete Order?</AlertDialogTitle>
            <AlertDialogDescription>
              Are you sure you want to delete this order? This action cannot be undone.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel className="max-md:h-11">Cancel</AlertDialogCancel>
            {/* The final confirm is the one solid danger. */}
            <AlertDialogAction
              className={cn(buttonVariants({ variant: 'destructive' }), 'max-md:h-11')}
              onClick={handleDelete}
              disabled={isDeleting}
            >
              {isDeleting ? 'Deleting...' : 'Delete'}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}
