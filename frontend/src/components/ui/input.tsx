import * as React from 'react'

import { cn } from '@/lib/utils'

// A controlled number box keeps what is typed until it is left. Callers clamp and default what
// they are given, and written back on each keystroke that turned an emptied box plus "5" into 15.
function useTypedNumber({ type, value, onChange, onBlur }: React.ComponentProps<'input'>) {
  const [draft, setDraft] = React.useState<{ text: string; seen?: unknown } | null>(null)
  if (type !== 'number' || value === undefined) return { value, onChange, onBlur }
  if (draft) {
    // The first render after a keystroke records what the caller made of it; a later change is
    // the caller's own and wins over the typed text.
    if (!('seen' in draft)) setDraft({ ...draft, seen: value })
    else if (!Object.is(draft.seen, value)) setDraft(null)
  }
  return {
    value: draft ? draft.text : value,
    onChange: (event: React.ChangeEvent<HTMLInputElement>) => {
      setDraft({ text: event.target.value })
      onChange?.(event)
    },
    onBlur: (event: React.FocusEvent<HTMLInputElement>) => {
      setDraft(null)
      onBlur?.(event)
    },
  }
}

function Input({
  className,
  type,
  value,
  onChange,
  onBlur,
  ...props
}: React.ComponentProps<'input'>) {
  const field = useTypedNumber({ type, value, onChange, onBlur })
  return (
    <input
      type={type}
      data-slot="input"
      className={cn(
        // 9px inside the 1px edge puts the text 10px from the outer edge.
        // Phones keep 16px text: iOS zooms the page into any field set smaller.
        'file:text-foreground placeholder:text-text-3 selection:bg-primary selection:text-primary-foreground bg-raised border-edge h-8 w-full min-w-0 rounded-md border px-[9px] py-1 text-base text-foreground transition-colors outline-none file:inline-flex file:h-7 file:border-0 file:bg-transparent file:text-sm file:font-medium disabled:pointer-events-none disabled:cursor-not-allowed disabled:opacity-50 md:text-sm',
        // An outline rather than a ring: its 2px offset stays clear on any ground, where a
        // ring offset would paint one fixed colour.
        'focus-visible:border-brand focus-visible:outline-solid focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring',
        'aria-invalid:border-loss',
        className
      )}
      {...props}
      {...field}
    />
  )
}

/** An unstyled number box with the same typed-text behaviour, for a figure that sits inside its own frame. */
function BareNumberInput({
  value,
  onChange,
  onBlur,
  ...props
}: Omit<React.ComponentProps<'input'>, 'type'>) {
  const field = useTypedNumber({ type: 'number', value, onChange, onBlur })
  return <input {...props} type="number" {...field} />
}

export { BareNumberInput, Input }
