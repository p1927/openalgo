import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { ChargesBreakdown } from './ChargesBreakdown'

describe('ChargesBreakdown currency', () => {
  it('shows a US fee in dollars, never rupees', () => {
    render(<ChargesBreakdown planCharges={{ currency: 'USD', total: { total_charges: 1.95 } }} />)
    expect(screen.getByRole('button').textContent).toContain('$1.95')
    expect(document.body.textContent).not.toContain('₹')
  })

  it('shows an Indian fee in rupees', () => {
    render(<ChargesBreakdown planCharges={{ currency: 'INR', total: { total_charges: 40 } }} />)
    expect(screen.getByRole('button').textContent).toContain('₹40')
  })
})
