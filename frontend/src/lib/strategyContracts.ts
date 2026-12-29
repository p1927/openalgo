import type { LegGreeks } from '@/components/strategy-builder/GreeksTab'
import { pricedLtp } from './optionGreeks'
import type { OptionType, StrategyLeg } from './strategyMath'
import type { OptionChainResponse, OptionData, OptionStrike } from '@/types/option-chain'

export interface ChainIdentity {
  exchange: string
  underlying: string
  expiry: string
}

export interface ResolvedLegMarket {
  exchange: string
  symbol: string
  expiry: string
  expiryTs: number | null
  lotSize: number
  tickSize: number
  /** Resolution succeeded against the current canonical listing. */
  contractValid: true
  marketPrice: number
  iv: number
  forwardPrice: number | null
  referenceUnderlying: number
  greeks: {
    delta: number | null
    gamma: number | null
    theta: number | null
    vega: number | null
  }
}

/** A fetched option chain paired with the derivative exchange used to fetch it. */
export interface ListedOptionChainResponse extends OptionChainResponse {
  exchange: string
}

const MONTH_CODES = 'JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC'.split(' ')

export function normalizeExpiryCode(expiry: string): string {
  if (!expiry) return ''
  // ISO `YYYY-MM-DD` is how a hub trade plan spells an expiry.
  const iso = /^(\d{4})-(\d{2})-(\d{2})$/.exec(expiry)
  if (iso) return `${iso[3]}${MONTH_CODES[Number(iso[2]) - 1]}${iso[1].slice(2)}`
  const parts = expiry.split('-')
  if (parts.length === 3) {
    return `${parts[0]}${parts[1].toUpperCase()}${parts[2].slice(-2)}`
  }
  return expiry.replace(/-/g, '').toUpperCase()
}

export function chainIdentity(exchange: string, underlying: string, expiry: string): string {
  return `${exchange}:${underlying}:${normalizeExpiryCode(expiry)}`
}

export function chainMatches(response: ListedOptionChainResponse, identity: ChainIdentity): boolean {
  return (
    response.exchange === identity.exchange &&
    response.underlying === identity.underlying &&
    normalizeExpiryCode(response.expiry_date) === normalizeExpiryCode(identity.expiry)
  )
}

export function contractPriceKey(exchange: string, symbol: string): string {
  return `${exchange}:${symbol}`
}

export function resolveListedOptionData(
  chain: OptionStrike[],
  optionType: OptionType,
  strike: number
): OptionData | null {
  const row = chain.find((item) => item.strike === strike)
  return (optionType === 'CE' ? row?.ce : row?.pe) ?? null
}

export function resolveOptionContract(
  response: ListedOptionChainResponse,
  optionType: OptionType,
  strike: number
): ResolvedLegMarket | null {
  const contract = resolveListedOptionData(response.chain, optionType, strike)
  if (contract === null) return null
  if (
    !Number.isInteger(contract.lotsize) ||
    contract.lotsize <= 0 ||
    typeof contract.tick_size !== 'number' ||
    !Number.isFinite(contract.tick_size) ||
    contract.tick_size <= 0
  ) {
    return null
  }

  return {
    exchange: response.exchange,
    symbol: contract.symbol,
    expiry: normalizeExpiryCode(response.expiry_date),
    expiryTs: response.expiry_ts ?? null,
    lotSize: contract.lotsize,
    tickSize: contract.tick_size,
    contractValid: true,
    marketPrice: pricedLtp(contract),
    iv: contract.implied_volatility ?? 0,
    forwardPrice: response.forward_price ?? null,
    referenceUnderlying: response.underlying_ltp,
    greeks: {
      delta: contract.delta ?? null,
      gamma: contract.gamma ?? null,
      theta: contract.theta ?? null,
      vega: contract.vega ?? null,
    },
  }
}

export function parseFinitePrice(raw: string | number): { value: number | null; error: string | null } {
  if (typeof raw === 'string' && raw.trim() === '') {
    return { value: null, error: 'Enter a price' }
  }

  const value = typeof raw === 'number' ? raw : Number(raw)
  if (!Number.isFinite(value)) return { value: null, error: 'Enter a finite price' }
  if (value < 0) return { value: null, error: 'Price must be zero or greater' }
  return { value, error: null }
}

/** A leg's Greeks from its live chain contract, else the ones saved with the leg, else null. */
export function positionLegGreeks(
  leg: StrategyLeg,
  contract:
    | Pick<OptionData, 'implied_volatility' | 'delta' | 'gamma' | 'theta' | 'vega'>
    | undefined
): LegGreeks {
  return {
    legId: leg.id,
    iv: contract?.implied_volatility ?? (leg.iv > 0 ? leg.iv : null),
    delta: contract?.delta ?? leg.marketGreeks?.delta ?? null,
    gamma: contract?.gamma ?? leg.marketGreeks?.gamma ?? null,
    theta: contract?.theta ?? leg.marketGreeks?.theta ?? null,
    vega: contract?.vega ?? leg.marketGreeks?.vega ?? null,
  }
}
