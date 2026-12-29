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

/** The owner's answer for an order whose broker reply was lost. Sends nothing to the broker. */
export function ResolveLostOrder({ strategyId, order }: { strategyId: number; order: Order }) {
  const queryClient = useQueryClient()
  const [open, setOpen] = useState(false)
  const [brokerOrderId, setBrokerOrderId] = useState('')
  const [price, setPrice] = useState('')
  const [earlierDay, setEarlierDay] = useState(false)
  const mutation = useMutation({
    mutationFn: (outcome: 'filled' | 'not_sent') =>
      resolveLostOrder(strategyId, order.id, {
        outcome,
        broker_order_id: brokerOrderId.trim() || undefined,
        average_price: price ? Number(price) : undefined,
        confirm_earlier_day: earlierDay,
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

  if (order.status !== 'pending' || order.broker_order_id) return null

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
