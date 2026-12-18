import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

// Fix round 7, item 2b: a slow request must only show a banner when a real
// /ping check confirms the server itself is slow or unreachable -- not for
// every merely-slow request (a slow AI call, or an unrelated page load that
// happens to be slow while a background job runs).
//
// Fix round 8, item 2: the banner is now a tri-state ('hidden' / 'waking' /
// 'trouble') rather than a boolean, so a real cold start (reachable, just
// slow) reads differently from a genuine connectivity problem (never
// reachable even after a patient retry). Each test gets a fresh module
// instance (coldStart.js keeps mutable module-level state) via
// vi.resetModules() + a dynamic import.

async function freshColdStart() {
  vi.resetModules();
  return import('./coldStart.js');
}

/** Mocks global fetch to resolve/reject per-call after a fixed delay, so fake timers can drive it deterministically. */
function queuedFetch(behaviors) {
  let call = 0;
  return vi.fn(() => {
    const behavior = behaviors[Math.min(call, behaviors.length - 1)];
    call += 1;
    return new Promise((resolve, reject) => {
      setTimeout(() => {
        if (behavior.fail) reject(new Error('network error'));
        else resolve({ ok: behavior.ok });
      }, behavior.delay);
    });
  });
}

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe('trackRequest / subscribeColdStart', () => {
  it('never shows the banner for a request that settles before the slow threshold', async () => {
    const { trackRequest, subscribeColdStart } = await freshColdStart();
    const seen = [];
    subscribeColdStart((state) => seen.push(state));

    const untrack = trackRequest();
    await vi.advanceTimersByTimeAsync(1000);
    untrack();
    await vi.advanceTimersByTimeAsync(5000);

    expect(seen).toEqual(['hidden']); // only the initial subscribe callback
  });

  it("shows 'waking' when the fast ping fails but a patient retry succeeds", async () => {
    vi.stubGlobal('fetch', queuedFetch([
      { delay: 4000, fail: true }, // fast ping (PING_TIMEOUT_MS) times out
      { delay: 100, ok: true }, // patient retry (WAKING_PING_TIMEOUT_MS) succeeds
    ]));
    const { trackRequest, subscribeColdStart } = await freshColdStart();
    const seen = [];
    subscribeColdStart((state) => seen.push(state));

    trackRequest();
    await vi.advanceTimersByTimeAsync(4000); // SLOW_THRESHOLD_MS -- fires the first probe
    await vi.advanceTimersByTimeAsync(4000); // fast ping's own timeout elapses, fails
    await vi.advanceTimersByTimeAsync(100); // patient retry resolves ok

    expect(seen).toEqual(['hidden', 'waking']);
  });

  it("shows 'trouble' when even the patient retry never gets a response", async () => {
    vi.stubGlobal('fetch', queuedFetch([
      { delay: 4000, fail: true },
      { delay: 45000, fail: true },
    ]));
    const { trackRequest, subscribeColdStart } = await freshColdStart();
    const seen = [];
    subscribeColdStart((state) => seen.push(state));

    trackRequest();
    await vi.advanceTimersByTimeAsync(4000);
    await vi.advanceTimersByTimeAsync(4000);
    await vi.advanceTimersByTimeAsync(45000);

    expect(seen).toEqual(['hidden', 'trouble']);
  });

  it('does NOT show the banner when a slow request is in flight but /ping responds OK quickly', async () => {
    vi.stubGlobal('fetch', queuedFetch([{ delay: 50, ok: true }]));
    const { trackRequest, subscribeColdStart } = await freshColdStart();
    const seen = [];
    subscribeColdStart((state) => seen.push(state));

    trackRequest();
    await vi.advanceTimersByTimeAsync(4000); // past SLOW_THRESHOLD_MS -- fires /ping
    await vi.advanceTimersByTimeAsync(50); // the mocked /ping resolves almost instantly

    expect(seen).toEqual(['hidden']); // never turned on -- this was just a slow AI call
  });

  it("clears the banner once every request has settled, if the state was 'waking'", async () => {
    vi.stubGlobal('fetch', queuedFetch([
      { delay: 4000, fail: true },
      { delay: 100, ok: true },
    ]));
    const { trackRequest, subscribeColdStart } = await freshColdStart();
    const seen = [];
    subscribeColdStart((state) => seen.push(state));

    const untrack = trackRequest();
    await vi.advanceTimersByTimeAsync(4000);
    await vi.advanceTimersByTimeAsync(4000);
    await vi.advanceTimersByTimeAsync(100);
    expect(seen).toEqual(['hidden', 'waking']);

    untrack();
    expect(seen).toEqual(['hidden', 'waking', 'hidden']);
  });

  it("does NOT auto-clear 'trouble' when the request settles -- it isn't tied to any one request", async () => {
    vi.stubGlobal('fetch', queuedFetch([
      { delay: 4000, fail: true },
      { delay: 45000, fail: true },
    ]));
    const { trackRequest, subscribeColdStart } = await freshColdStart();
    const seen = [];
    subscribeColdStart((state) => seen.push(state));

    const untrack = trackRequest();
    await vi.advanceTimersByTimeAsync(4000);
    await vi.advanceTimersByTimeAsync(4000);
    await vi.advanceTimersByTimeAsync(45000);
    expect(seen).toEqual(['hidden', 'trouble']);

    untrack();
    expect(seen).toEqual(['hidden', 'trouble']); // unchanged -- only a successful probe clears 'trouble'
  });
});

describe('retryConnection', () => {
  it('re-probes immediately and reports "ok" when the server answers', async () => {
    vi.stubGlobal('fetch', queuedFetch([{ delay: 10, ok: true }]));
    const { retryConnection, subscribeColdStart } = await freshColdStart();
    const seen = [];
    subscribeColdStart((state) => seen.push(state));

    const resultPromise = retryConnection();
    await vi.advanceTimersByTimeAsync(10);
    const result = await resultPromise;

    expect(result).toBe('ok');
    expect(seen).toEqual(['hidden']); // was already hidden; 'ok' keeps it that way
  });

  it("sets the banner to 'trouble' when both the fast and patient probes fail", async () => {
    vi.stubGlobal('fetch', queuedFetch([
      { delay: 4000, fail: true },
      { delay: 45000, fail: true },
    ]));
    const { retryConnection, subscribeColdStart } = await freshColdStart();
    const seen = [];
    subscribeColdStart((state) => seen.push(state));

    const resultPromise = retryConnection();
    await vi.advanceTimersByTimeAsync(4000);
    await vi.advanceTimersByTimeAsync(45000);
    const result = await resultPromise;

    expect(result).toBe('trouble');
    expect(seen).toEqual(['hidden', 'trouble']);
  });
});
