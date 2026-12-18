// One small store with pub/sub. Screens subscribe and re-read what they need.

export const store = {
  health: null,     // GET /health
  samples: [],      // GET /api/samples
  live: false,      // live analysis possible on this server
  run: null,        // the analysis on screen (see run.js)
};

const subs = new Set();
export function subscribe(fn) { subs.add(fn); return () => subs.delete(fn); }
export function emit(kind) { for (const fn of [...subs]) fn(kind); }
