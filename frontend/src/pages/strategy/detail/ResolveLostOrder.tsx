import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import { resolveLostOrder, strategyQueryKeys } from '@/api/strategy_module'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import type { Order } from '@/types/strategy_module'
import { showToast } from '@/utils/toast'

/** The owner's answer for an order the app cannot settle alone. Sends nothing to the broker. */
export function ResolveLostOrder({ strategyId, order }: { strategyId: number; order: Order }) {
  const queryClient = useQueryClient()
  const [open, setOpen] = useState(false)
  const [brokerOrderId, setBrokerOrderId] = useState('')
  const [price, setPrice] = useState('')
  const [earlierDay, setEarlierDay] = useState(false)
  const [filled, setFilled] = useState('')
  const [extraPosition, setExtraPosition] = useState(false)
  const mutation = useMutation({
    mutationFn: (outcome: 'filled' | 'not_sent' | 'cancelled') =>
      resolveLostOrder(strategyId, order.id, {
        outcome,
        filled_qty: outcome === 'cancelled' ? Number(filled) : undefined,
        broker_order_id: brokerOrderId.trim() || undefined,
        average_price: price ? Number(price) : undefined,
        confirm_earlier_day: earlierDay,
        confirm_extra_position: extraPosition || undefined,
      }),
    onSuccess: (status) => {
      showToast.success(`Order resolved: ${status}`)
      setOpen(false)
      queryClient.invalidateQueries({ queryKey: strategyQueryKeys.strategy(strategyId) })
      queryClient.invalidateQueries({ queryKey: strategyQueryKeys.orders(strategyId) })
    },
    onError: (err: Error & { response?: { data?: { message?: string } } }) =>
      showToast.error(err.response?.data?.message || err.message || 'Could not resolve the order'),
  })

  const hasId = Boolean(order.broker_order_id)
  if (order.status !== 'pending' && !(hasId && order.status === 'open')) return null

  if (hasId) {
    const filledNumber = Number(filled)
    const validFilled =
      filled !== '' &&
      Number.isInteger(filledNumber) &&
      filledNumber >= 0 &&
      filledNumber <= order.qty
    return (
      <>
        <Button size="sm" variant="outline" onClick={() => setOpen(true)}>
          Resolve
        </Button>
        <Dialog open={open} onOpenChange={setOpen}>
          <DialogContent className="sm:max-w-sm">
            <DialogHeader>
              <DialogTitle>Settle cancelled order</DialogTitle>
              <DialogDescription>
                {order.action} {order.qty} {order.symbol}, order {order.broker_order_id}. Use this
                only when the order is cancelled at your broker. In the broker's app, check this
                order's filled quantity and average price, and your position. A wrong quantity can
                make a later exit too large. Resolving sends nothing, but the strategy then manages
                what is left again: a stop or target already crossed sends an exit for it right
                away.
              </DialogDescription>
            </DialogHeader>
            <div className="flex flex-col gap-3">
              <Label htmlFor="cancel-filled">Filled quantity (0 to {order.qty})</Label>
              <Input
                id="cancel-filled"
                type="number"
                min={0}
                max={order.qty}
                value={filled}
                onChange={(e) => setFilled(e.target.value)}
              />
              <Label htmlFor="cancel-price">Average fill price (if anything filled)</Label>
              <Input
                id="cancel-price"
                type="number"
                value={price}
                onChange={(e) => setPrice(e.target.value)}
              />
              <Label className="flex items-center gap-2">
                <Checkbox
                  checked={earlierDay}
                  onCheckedChange={(value) => setEarlierDay(value === true)}
                />
                Earlier trading day: I checked the contract note
              </Label>
              <Label className="flex items-center gap-2">
                <Checkbox
                  checked={extraPosition}
                  onCheckedChange={(value) => setExtraPosition(value === true)}
                />
                I also hold this contract outside my strategies
              </Label>
            </div>
            <DialogFooter>
              <Button
                disabled={mutation.isPending || !validFilled || (filledNumber > 0 && !price)}
                onClick={() => mutation.mutate('cancelled')}
              >
                Settle as cancelled
              </Button>
            </DialogFooter>
          </DialogContent>
        </Dialog>
      </>
    )
  }

  return (
    <>
      <Button size="sm" variant="outline" onClick={() => setOpen(true)}>
        Resolve
      </Button>
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="sm:max-w-sm">
          <DialogHeader>
            <DialogTitle>Resolve lost reply</DialogTitle>
            <DialogDescription>
              {order.action} {order.qty} {order.symbol}. Check your broker's order book first.
              Nothing is sent to the broker.
            </DialogDescription>
          </DialogHeader>
          <div className="flex flex-col gap-3">
            <Label htmlFor="lost-order-id">Broker order id (if the broker has it)</Label>
            <Input
              id="lost-order-id"
              value={brokerOrderId}
              onChange={(e) => setBrokerOrderId(e.target.value)}
            />
            <Label className="flex items-center gap-2">
              <Checkbox
                checked={earlierDay}
                onCheckedChange={(value) => setEarlierDay(value === true)}
              />
              Earlier trading day: I checked the contract note
            </Label>
            {earlierDay && (
              <>
                <Label htmlFor="lost-price">Average fill price (if it filled)</Label>
                <Input
                  id="lost-price"
                  type="number"
                  value={price}
                  onChange={(e) => setPrice(e.target.value)}
                />
              </>
            )}
          </div>
          <DialogFooter>
            <Button
              variant="outline"
              disabled={mutation.isPending || Boolean(brokerOrderId.trim())}
              onClick={() => mutation.mutate('not_sent')}
            >
              Not sent
            </Button>
            <Button
              disabled={mutation.isPending || !brokerOrderId.trim()}
              onClick={() => mutation.mutate('filled')}
            >
              Link broker order
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  )
}
