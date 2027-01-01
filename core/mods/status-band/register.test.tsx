import { describe, expect, mock, test } from 'claude-code/testing'

const SESSION = { surface: 'mobile', isInteractive: true, cwd: '/work' } as const
const DRAW = { component: 'AbovePrompt', surface: 'mobile', requestId: 'strip', viewport: { columns: 60, rows: 30 }, props: {} } as never
const RUN = { slug: 'o/a', detail: '', stories: ['#3160 landing'], landed: 14, left: 76, heads_down: '' }
const RUNS = [{ ...RUN, repo: 'OliverCode', state: 'building' }, { ...RUN, repo: 'SecondRepo', slug: 'o/b', state: 'waiting', detail: 'for a free builder, 40 min', stories: [], landed: 0, left: 9 }]
const WHERE = { lines: [], needs: [{ repo: 'SecondRepo', line: 'Pick a name. Your choice.', full: '#4 Pick a name' }], spend: '$1.20', problem: '', building: 1, landed: 3, landed_by: { OliverCode: ['3160'] }, updated: '4:15 p.m. EST', runs: RUNS }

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
  test('two runs are named and listed, and Stop on one repo asks twice before it stops only that repo', async ($, on) => {
    const calls = cli(on, WHERE)
    mock.clock(on)
    await Promise.all([$.session.start(SESSION), $.session.start(SESSION)]) // the second start's refresh falls due while the first request is out
    expect(calls.filter(argv => argv[1] === 'where')).toHaveLength(1)
    const text = await drawn($)
    for (const part of ['2 runs: OliverCode, SecondRepo', '3 landed today in every repo', '$1.20', '1 waiting on you', 'last updated 4:15 p.m. EST']) {
      expect(text).toContain(part)
    }
    expect(text.split('in every repo')).toHaveLength(2)
    await press($, 'runs')
    const list = await drawn($)
    expect(list).toContain('SecondRepo   Waiting for a free builder, 40 min')
    expect(list).toContain('OliverCode   Building   #3160 landing')
    await press($, 'stop-SecondRepo')
    expect(calls.filter(argv => argv[1] === 'drain')).toEqual([])
    await drawn($)
    await press($, 'stop-SecondRepo')
    expect(calls.filter(argv => argv[1] === 'drain')).toEqual([['olivercode', 'drain', 'SecondRepo', '--stop']])
    expect(calls.at(-1)).toEqual(['olivercode', 'where', '--json', '--fresh'])
  })

  test('Stop all stops every run, and a waiting or died run is never called no run', async ($, on) => {
    const calls = cli(on, { ...WHERE, building: 0, runs: [{ ...RUNS[1], state: 'died', detail: 'at 4:15 p.m. EST' }] })
    mock.clock(on)
    await $.session.start(SESSION)
    const text = await drawn($)
    expect(text).toContain('1 run: SecondRepo')
    expect(text).not.toContain('No run')
    await press($, 'stop-all')
    await drawn($)
    await press($, 'stop-all')
    expect(calls.filter(argv => argv[1] === 'drain')).toEqual([['olivercode', 'drain', '--stop']])
  })

  test('no run is one line, and an unreadable status says so', async ($, on) => {
    cli(on, { ...WHERE, building: 0, runs: [], updated: null })
    mock.clock(on)
    await $.session.start(SESSION)
    const shown = await drawn($)
    expect(shown).toContain('No run · 3 landed today in every repo · 1 waiting on you')
    expect(shown).not.toContain('Status is unavailable.')
  })

  test('a failing where shows status is unavailable', async ($, on) => {
    cli(on, null)
    mock.clock(on)
    await $.session.start(SESSION)
    expect(await drawn($)).toContain('Status is unavailable.')
  })

  test('an answer without landed_by shows status is unavailable', async ($, on) => {
    const { landed_by: _, ...without } = WHERE
    cli(on, without)
    mock.clock(on)
    await $.session.start(SESSION)
    expect(await drawn($)).toContain('Status is unavailable.')
  })
})
