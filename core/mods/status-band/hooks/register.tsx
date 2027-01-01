import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register, Timer } from 'claude-code'

import type { Strip, Where } from '../types'

const REFRESH_MS = 30000
const strip = atom({ plugin: 'status-band', key: 'strip' } as const, {}, { shape: 'strip-1' })
let timer: Timer | undefined
let busy = false // a `where --json` request is out: a refresh that falls due meanwhile starts none
let again = false // a Stop asked for a fresh answer while one was out, so the request that returns asks once more

const olivercode = (...args: string[]) => ['olivercode', ...args]

async function refresh($: EngineInterface, fresh = false): Promise<void> {
  if (busy) {
    again ||= fresh
    return
  }
  busy = true
  let next: Strip
  try {
    const out = await $.process.run(olivercode('where', '--json', ...(fresh ? ['--fresh'] : [])))
    const text = typeof out === 'string' ? out : (out as { stdout?: string }).stdout ?? ''
    const where = JSON.parse(text) as Where
    const drawnAsText = typeof where.spend === 'string' && (typeof where.updated === 'string' || where.updated === null) // null with no run log
    const drawnAsCount = [where.building, where.landed].every(v => typeof v === 'number')
    if (!Array.isArray(where.needs) || !Array.isArray(where.runs) || !drawnAsCount || !drawnAsText
      || typeof where.landed_by !== 'object' || where.landed_by === null) {
      throw new Error('where --json has no figures')
    }
    next = { where, failed: false }
  } catch {
    next = { failed: true }
  }
  busy = false
  // A refresh drops a waiting stop, so a first press never stands for long.
  await update($, strip, was => ({ view: was.view, ...next, confirmStop: undefined }))
  if (again) {
    again = false
    await refresh($, true)
  }
}

/** A first press on a Stop only asks; a second one on the same Stop ends that repo's run, or every run, after its work in progress. */
async function stop($: EngineInterface, target: string): Promise<void> {
  if ((await read($, strip)).confirmStop !== target) {
    await update($, strip, was => ({ ...was, confirmStop: target }))
    return
  }
  await update($, strip, was => ({ ...was, confirmStop: undefined }))
  await $.process.run(target === '*' ? olivercode('drain', '--stop') : olivercode('drain', target, '--stop'))
  await refresh($, true)
}

const show = ($: EngineInterface, view: Strip['view']) =>
  update($, strip, was => ({ ...was, view: was.view === view ? undefined : view }))

const details = ($: EngineInterface, line: string) =>
  update($, strip, was => ({ ...was, detail: was.detail === line ? undefined : line }))

const ASK = 'Press again to stop after the work in progress'
const noun = (n: number, word: string) => `${n} ${word}${n === 1 ? '' : 's'}`

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    if (timer === undefined) {
      timer = $.clock.every(REFRESH_MS, () => void refresh($))
    }
    void refresh($)
    return next(e)
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const { Box, Text, Button } = $.ui.resolve(e)
    const now = await read($, strip)
    const where = now.where

    if (now.failed || where === undefined) {
      return <Box><Text>{now.failed ? 'Status is unavailable.' : 'Status is loading.'}</Text></Box>
    }
    const waiting = `${where.needs.length} waiting on you`
    const runs = where.runs
    const repos = runs.map(r => r.repo)
    const named = repos.length > 3 ? `${repos.slice(0, 3).join(', ')} and ${repos.length - 3} more` : repos.join(', ')
    const updated = where.updated ? ` · last updated ${where.updated}` : ''
    const line = runs.length
      ? `${noun(runs.length, 'run')}: ${named} · ${where.building} building · ${where.landed} landed today in every repo · drain spend today ${where.spend} · ${waiting}${updated}`
      : `No run · ${where.landed} landed today in every repo · ${waiting}${updated}`
    const stopLabel = (target: string) => (now.confirmStop === target ? ASK : 'Stop')

    return (
      <Box flexDirection="column">
        <Box flexDirection="row" flexWrap="wrap" columnGap="md">
          <Text>{line}</Text>
          <Button key="runs" label="Runs" onPress={() => show($, 'runs')}>Runs</Button>
          <Button key="needs" label="Needs me" onPress={() => show($, 'needs')}>Needs me</Button>
          <Button key="today" label="Today" onPress={() => show($, 'today')}>Today</Button>
          {runs.length > 0 && (
            <Button key="stop-all" label={now.confirmStop === '*' ? ASK : 'Stop all'} onPress={() => stop($, '*')}>
              {now.confirmStop === '*' ? ASK : 'Stop all'}
            </Button>
          )}
        </Box>
        {now.view === 'runs' && runs.map(r => (
          <Box key={`run-${r.repo}`} flexDirection="row" flexWrap="wrap" columnGap="md">
            <Text>{[r.repo, r.state[0].toUpperCase() + r.state.slice(1) + (r.detail ? ` ${r.detail}` : ''), r.stories.join(', '), r.heads_down,
              `${r.landed} landed · ${r.left} left`].filter(Boolean).join('   ')}</Text>
            <Button key={`stop-${r.repo}`} label={stopLabel(r.repo)} onPress={() => stop($, r.repo)}>{stopLabel(r.repo)}</Button>
          </Box>
        ))}
        {now.view === 'runs' && !runs.length && <Text key="no-runs">No run.</Text>}
        {now.view === 'needs' && <Text>{`Needs me: ${noun(where.needs.length, 'decision')}`}</Text>}
        {now.view === 'needs' && !where.needs.length && <Text>Nothing waits on you.</Text>}
        {now.view === 'needs' && where.needs.map((n, i) => (
          <Box key={`need-${i}`} flexDirection="column">
            {(i === 0 || where.needs[i - 1].repo !== n.repo) && n.repo && <Text>{n.repo}</Text>}
            <Box flexDirection="row" columnGap="md">
              <Text>{n.line}</Text>
              <Button key={`details-${i}`} label="Details" onPress={() => details($, n.line)}>Details</Button>
            </Box>
            {now.detail === n.line && <Text>{n.full}</Text>}
            {now.detail === n.line && <Text>{'Answer with: olivercode owner done ID --answer "TEXT"'}</Text>}
          </Box>
        ))}
        {now.view === 'today' && (Object.keys(where.landed_by).length
          ? Object.entries(where.landed_by).map(([repo, ns]) => <Text key={`landed-${repo}`}>{`${repo}: ${ns.map(n => `#${n}`).join(', ')}`}</Text>)
          : [<Text key="none">Nothing landed today.</Text>])}
      </Box>
    )
  })
}
