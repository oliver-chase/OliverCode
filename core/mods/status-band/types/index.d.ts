/** What `olivercode where --json` prints; the strip reads it and computes nothing. */
export type Where = {
  needs: string[]
  spend: string
  building: number
  landed: number
  /** Seconds since the newest log row; null with no log. */
  age: number | null
}

export type Strip = {
  /** The last good read; absent until one succeeds. */
  where?: Where
  /** The last read failed: the strip says status is unavailable. */
  failed?: boolean
  /** The list the owner opened. */
  view?: 'needs' | 'today'
  /** A first press on Stop waits for a second one. */
  confirmStop?: boolean
}

declare module 'claude-code' {
  interface PluginState {
    'status-band': { strip: Shaped<Strip> }
  }
}
