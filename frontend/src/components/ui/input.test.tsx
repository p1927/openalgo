/**
 * A number box must hold what is typed. Callers clamp and default what they are given
 * (`Math.max(1, n || 1)`), and written straight back that turned an emptied box plus "5" into 15.
 */
import { useState } from 'react'
import { describe, expect, it } from 'vitest'
import { render, screen, userEvent } from '@/test/test-utils'
import { BareNumberInput, Input } from './input'

function Clamped({ fallback, onValue }: { fallback: number; onValue?: (n: number) => void }) {
  const [n, setN] = useState(70)
  return (
    <>
      <Input
        type="number"
        aria-label="qty"
        value={n}
        onChange={(e) => {
          const next = Math.max(1, Number.parseInt(e.target.value, 10) || fallback)
          setN(next)
          onValue?.(next)
        }}
      />
      <button type="button" onClick={() => setN(200)}>
        set
      </button>
    </>
  )
}

describe('Input type=number', () => {
  it.each([
    1, 100,
  ])('takes the figure typed into an emptied box (fallback %i)', async (fallback) => {
    let last = 0
    render(
      <Clamped
        fallback={fallback}
        onValue={(n) => {
          last = n
        }}
      />
    )
    const box = screen.getByRole('spinbutton', { name: 'qty' })
    await userEvent.clear(box)
    expect(box).toHaveValue(null)
    await userEvent.type(box, '5')
    expect(box).toHaveValue(5)
    expect(last).toBe(5)
  })

  it('shows the figure the caller holds once the box is left', async () => {
    render(<Clamped fallback={1} />)
    const box = screen.getByRole('spinbutton', { name: 'qty' })
    await userEvent.clear(box)
    await userEvent.tab()
    expect(box).toHaveValue(1)
  })

  it('gives way to a figure the caller changes by other means', async () => {
    render(<Clamped fallback={1} />)
    const box = screen.getByRole('spinbutton', { name: 'qty' })
    await userEvent.clear(box)
    await userEvent.type(box, '8')
    await userEvent.click(screen.getByRole('button', { name: 'set' }))
    expect(box).toHaveValue(200)
  })
})

describe('BareNumberInput', () => {
  it('takes the figure typed into an emptied box, as Input does', async () => {
    function Lots() {
      const [lots, setLots] = useState(1)
      return (
        <BareNumberInput
          aria-label="lots"
          value={lots}
          onChange={(e) => setLots(Math.max(1, Number(e.target.value) || 1))}
        />
      )
    }
    render(<Lots />)
    const box = screen.getByRole('spinbutton', { name: 'lots' })
    await userEvent.clear(box)
    await userEvent.type(box, '5')
    expect(box).toHaveValue(5)
  })
})
