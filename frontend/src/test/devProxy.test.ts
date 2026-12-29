/**
 * The dev server must hand every backend write to Flask. It once listed routes one by one, so
 * cancel, modify and close answered 404 under `npm run dev` while working in a build.
 */
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, it } from 'vitest'

const SRC = readFileSync(join(process.cwd(), 'vite.config.ts'), 'utf8')

describe('dev server proxy', () => {
  it('ends with a rule that sends writes and JSON reads to the backend', () => {
    const rule = /^\/(?!@|src\/|node_modules\/)/
    expect(SRC).toContain("'^/(?!@|src/|node_modules/)'")
    for (const path of [
      '/cancel_order',
      '/close_position',
      '/modify_gtt_order',
      '/python/start/x',
    ]) {
      expect(rule.test(path)).toBe(true)
    }
    for (const path of ['/src/main.tsx', '/@vite/client', '/node_modules/.vite/x.js']) {
      expect(rule.test(path)).toBe(false)
    }
  })
})
