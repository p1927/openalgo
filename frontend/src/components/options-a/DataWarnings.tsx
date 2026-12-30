import { Notice } from '@/components/ui/alert'

/** What the server said about the data behind these figures (old spot, unpriced strikes, holed candles). */
export function DataWarnings({ warnings }: { warnings?: string[] }) {
  if (!warnings?.length) return null
  return (
    <Notice tone="warning" size="compact" className="rounded-none border-x-0">
      {warnings.map((warning) => (
        <p key={warning}>{warning}</p>
      ))}
    </Notice>
  )
}
