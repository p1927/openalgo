import { act, renderHook } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { usePendingIds } from './usePendingIds'

describe('usePendingIds', () => {
  it('keeps the first row pending while a second row sends', () => {
    const { result } = renderHook(() => usePendingIds<number>())
    act(() => {
      result.current.begin(1)
      result.current.begin(2)
    })
    expect([...result.current.pending]).toEqual([1, 2])
    act(() => result.current.end(2))
    expect([...result.current.pending]).toEqual([1])
    act(() => result.current.end(1))
    expect(result.current.pending.size).toBe(0)
  })

  it('refuses a second press on a row that is already sending', () => {
    const { result } = renderHook(() => usePendingIds<string>())
    let first = false
    let second = true
    act(() => {
      first = result.current.begin('x')
      second = result.current.begin('x')
    })
    expect(first).toBe(true)
    expect(second).toBe(false)
    act(() => result.current.end('x'))
    let again = false
    act(() => {
      again = result.current.begin('x')
    })
    expect(again).toBe(true)
  })
})
