import { describe, expect, mock, test } from 'claude-code/testing'

const SESSION = { surface: 'mobile', isInteractive: true, cwd: '/work' } as const
const DRAW = { component: 'AbovePrompt', surface: 'mobile', requestId: 'strip', viewport: { columns: 60, rows: 30 }, props: {} } as never
const WHERE = { lines: [], needs: ['#4 Pick a name'], spend: '$1.20', problem: '', building: 2, landed: 3, age: 12, heads_down: true }

/** Seats `olivercode` under the strip: `where --json` answers `reply` (or fails with null), and every call is recorded. */
function cli(on: any, reply: unknown) {
  const calls: string[][] = []
  on('session.start', ($: unknown, e: { cwd: string }) => ({ cwd: e.cwd }))
  on('process.run', ($: unknown, e: { argv: string[] }) => {
    calls.push(e.argv)
    return reply === null && e.argv[1] === 'where' ? { deny: 'olivercode: not found' } : { value: { stdout: JSON.stringify(reply), code: 0 } }
  })
  return calls
}

const words = (node: unknown): string => (typeof node === 'string' ? node : ((node as { children?: unknown[] })?.children ?? []).map(words).join(' '))
/** The strip's words as the mobile surface draws them: mounted (the surface holds it to its element table), then read from the render. */
async function drawn($: any): Promise<string> {
  const mounted = await $.ui.mount({ ...DRAW, plugin: 'status-band' })
  await mounted.unmount()
  expect(mounted.surface).toBe('mobile')
  return words(await $.ui.render(DRAW))
}
const press = ($: any, key: string) => $.ui.press({ plugin: 'status-band', key })

describe('the strip on the mobile surface', () => {
  test('a run building shows the figures and a first press on Stop only asks', async ($, on) => {
    const calls = cli(on, WHERE)
    mock.clock(on)
    await $.session.start(SESSION)
    const text = await drawn($)
    for (const part of ['2 building', '3 landed today', '$1.20', '1 waiting on you', '12s old']) {
      expect(text).toContain(part)
    }
    await press($, 'stop')
    expect(calls.filter(argv => argv[1] === 'drain')).toEqual([])
    await drawn($)
    await press($, 'stop')
    expect(calls.filter(argv => argv[1] === 'drain')).toEqual([['olivercode', 'drain', '--stop']])
  })

  test('a plain drain building shows figures but no Stop button', async ($, on) => {
    const calls = cli(on, { ...WHERE, building: 2, heads_down: false })
    mock.clock(on)
    await $.session.start(SESSION)
    const text = await drawn($)
    expect(text).toContain('2 building')
    expect(text).not.toContain('Stop')
  })

  test('no run is one line, and an unreadable status says so', async ($, on) => {
    cli(on, { ...WHERE, building: 0 })
    mock.clock(on)
    await $.session.start(SESSION)
    expect(await drawn($)).toContain('No run is building · 1 waiting on you')
  })

  test('a failing where shows status is unavailable', async ($, on) => {
    cli(on, null)
    mock.clock(on)
    await $.session.start(SESSION)
    expect(await drawn($)).toContain('Status is unavailable.')
  })
})
