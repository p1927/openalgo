import { readdirSync, readFileSync } from 'node:fs'
import { join, relative } from 'node:path'
import { describe, expect, it } from 'vitest'

// Under a replay the machine clock is not the data's time: a screen that says when its data was
// last read names it through useReadTime (hooks/useSimulatorStatus.ts).
// ponytail: matches the caption's words, so a time captioned some other way passes.
const CAPTION = /Last [Uu]pdated?\b[:{ ]*[{$]|Not (updating|streaming)\. Last|Last updated \(/

/** Times the server stamped or ages between two readings, not this machine's clock at a read. */
const OWN_TIMES = ['components/agent/viz/live.tsx', 'pages/HealthMonitor.tsx']

const src = join(__dirname)

describe('a "last updated" caption', () => {
  it('takes its time from useReadTime', () => {
    const wrong = (readdirSync(src, { recursive: true }) as string[])
      .filter((file) => file.endsWith('.tsx') && !file.endsWith('.test.tsx'))
      .map((file) => relative(src, join(src, file)).replaceAll('\\', '/'))
      .filter((file) => !OWN_TIMES.includes(file))
      .filter((file) => {
        const text = readFileSync(join(src, file), 'utf8')
        return CAPTION.test(text) && !text.includes('useReadTime(')
      })
    expect(wrong).toEqual([])
  })
})
