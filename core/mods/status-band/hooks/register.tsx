import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register, Timer } from 'claude-code'

import type { Strip, Where } from '../types'

const REFRESH_MS = 30000
const strip = atom({ plugin: 'status-band', key: 'strip' } as const, {}, { shape: 'strip-1' })
let timer: Timer | undefined

const olivercode = (...args: string[]) => ['olivercode', ...args]

async function refresh($: EngineInterface): Promise<void> {
  let next: Strip
  try {
    const out = await $.process.run(olivercode('where', '--json'))
    const text = typeof out === 'string' ? out : (out as { stdout?: string }).stdout ?? ''
    const where = JSON.parse(text) as Where
    if (!Array.isArray(where.needs) || typeof where.building !== 'number') {
      throw new Error('where --json has no figures')
    }
    next = { where, failed: false }
  } catch {
    next = { failed: true }
  }
  // A refresh drops a waiting stop, so a first press never stands for long.
  await update($, strip, was => ({ view: was.view, ...next, confirmStop: false }))
}

async function stop($: EngineInterface): Promise<void> {
  if (!(await read($, strip)).confirmStop) {
    await update($, strip, was => ({ ...was, confirmStop: true }))
    return
  }
  await update($, strip, was => ({ ...was, confirmStop: false }))
  const result = await $.process.run(olivercode('drain', '--stop'))
  await refresh($)
}

const show = ($: EngineInterface, view: Strip['view']) =>
  update($, strip, was => ({ ...was, view: was.view === view ? undefined : view }))

const age = (s: number | null) => (s === null ? 'no data yet' : s < 90 ? `${s}s old` : s < 5400 ? `${Math.round(s / 60)}m old` : `${Math.round(s / 3600)}h old`)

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
    const running = where.building > 0
    const isHeadsDown = where.heads_down === true
    const line = running
      ? `${where.building} building · ${where.landed} landed today · spend ${where.spend} · ${waiting} · data ${age(where.age)}`
      : `No run is building · ${waiting}`

    return (
      <Box flexDirection="column">
        <Box flexDirection="row" flexWrap="wrap" columnGap="md">
          <Text>{line}</Text>
          <Button key="needs" label="Needs me" onPress={() => show($, 'needs')}>Needs me</Button>
          <Button key="today" label="Today" onPress={() => show($, 'today')}>Today</Button>
          {running && isHeadsDown && (
            <Button key="stop" label={now.confirmStop ? 'Press again to stop after the work in progress' : 'Stop'} onPress={() => stop($)}>
              {now.confirmStop ? 'Press again to stop after the work in progress' : 'Stop'}
            </Button>
          )}
        </Box>
        {now.view === 'needs' && (where.needs.length ? where.needs : ['Nothing waits on you.']).map((n, i) => <Text key={`need-${i}`}>{n}</Text>)}
        {now.view === 'today' && <Text key="figures">{`Landed ${where.landed} · spend ${where.spend} · data ${age(where.age)}`}</Text>}
      </Box>
    )
  })
}
