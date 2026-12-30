import { useBrokerStore } from '@/stores/brokerStore'

/** The word for a price feed that is updating. Never "Live" under the simulator broker: its prices
 * are a replay or a recording, and SimulatorModeBadge says which. */
export function useFeedWord(): 'Live' | 'Streaming' {
  return useBrokerStore((s) => s.capabilities?.broker_name) === 'stock_simulator'
    ? 'Streaming'
    : 'Live'
}
