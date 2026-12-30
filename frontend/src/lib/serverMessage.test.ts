import { describe, expect, it } from 'vitest'
import { serverMessage } from './serverMessage'

describe('serverMessage', () => {
  it('shows what the server said, such as log in again, and never a page of HTML', () => {
    const said = 'Your Dhan session has expired. Log in to Dhan again in OpenAlgo.'
    expect(serverMessage({ response: { data: { message: said } } }, 'Failed')).toBe(said)
    expect(serverMessage({ response: { data: { message: '<html>502</html>' } } }, 'Failed')).toBe(
      'Failed'
    )
    expect(serverMessage(new Error('Network Error'), 'Failed')).toBe('Failed')
  })
})
