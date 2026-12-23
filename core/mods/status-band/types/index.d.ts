/** One repo's run in `olivercode where --json`. */
export type Run = {
  repo: string
  slug: string
  state: 'building' | 'stopping' | 'waiting' | 'stuck' | 'died'
  /** What a waiting run waits for, why a run is stuck, or when a run died. */
  detail: string
  /** The stories in work, each with its stage. */
  stories: string[]
  landed: number
  left: number
  /** The heads down time and spending limits, or ''. */
  heads_down: string
}

/** What `olivercode where --json` prints; the strip reads it and computes nothing. */
export type Where = {
  /** Each open decision: its repo, its line, and the whole text Details opens. */
  needs: { repo: string; line: string; full: string }[]
  spend: string
  building: number
  /** Stories landed today in every repo, and their numbers by repo. */
  landed: number
  landed_by: Record<string, string[]>
  /** The newest log row's local time, such as "4:15 p.m. EST"; null with no log. */
  updated: string | null
  runs: Run[]
}

export type Strip = {
  /** The last good read; absent until one succeeds. */
  where?: Where
  /** The last read failed: the strip says status is unavailable. */
  failed?: boolean
  /** The list the owner opened. */
  view?: 'runs' | 'needs' | 'today'
  /** The repo whose Stop got a first press, or '*' for Stop all; a second press confirms. */
  confirmStop?: string
  /** The Needs me line whose Details is open. */
  detail?: string
}

declare module 'claude-code' {
  interface PluginState {
    'status-band': { strip: Shaped<Strip> }
  }
}
