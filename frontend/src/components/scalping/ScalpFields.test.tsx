import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { StrikeSelect } from './ScalpFields'

describe('StrikeSelect', () => {
  it('leaves out a strike that has no contract on its side instead of crashing', async () => {
    render(
      <StrikeSelect
        label="Call strike"
        side="ce"
        value="24200"
        onValueChange={() => {}}
        placeholder="Strike"
        chain={[
          { strike: 24200, ce: { symbol: 'A', label: 'ATM' }, pe: null },
          { strike: 24250, ce: null, pe: { symbol: 'B', label: 'ITM1' } },
        ]}
      />
    )
    fireEvent.keyDown(screen.getByRole('combobox'), { key: 'ArrowDown' })
    expect(await screen.findAllByRole('option')).toHaveLength(1)
    expect(screen.getByRole('option').textContent).toContain('24200 (ATM)')
  })
})
