import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

// Fix round 7, item 2b: a slow request must only show the "waking up"
// banner when a real /ping check confirms the server itself is slow or
// unreachable -- not for every merely-slow request (a slow AI call, or an
// unrelated page load that happens to be slow while a background job
// runs). Each test gets a fresh module instance (coldStart.js keeps
// mutable module-level state) via vi.resetModules() + a dynamic import.

async function freshColdStart() {
  vi.resetModules();
  return import('./coldStart.js');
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
    subscribeColdStart((visible) => seen.push(visible));

    const untrack = trackRequest();
    await vi.advanceTimersByTimeAsync(1000);
    untrack();
    await vi.advanceTimersByTimeAsync(5000);

    expect(seen).toEqual([false]); // only the initial subscribe callback
  });

  it('shows the banner when a slow request is still in flight and /ping is also slow/failing', async () => {
    vi.stubGlobal('fetch', vi.fn(() => new Promise((_resolve, reject) => {
      setTimeout(() => reject(new Error('network error')), 4000);
    })));
    const { trackRequest, subscribeColdStart } = await freshColdStart();
    const seen = [];
    subscribeColdStart((visible) => seen.push(visible));

    trackRequest();
    await vi.advanceTimersByTimeAsync(4000); // past SLOW_THRESHOLD_MS, /ping fires
    await vi.advanceTimersByTimeAsync(4000); // past PING_TIMEOUT_MS -- ping itself fails

    expect(seen).toEqual([false, true]);
  });

  it('does NOT show the banner when a slow request is in flight but /ping responds OK quickly', async () => {
    vi.stubGlobal('fetch', vi.fn(() => Promise.resolve({ ok: true })));
    const { trackRequest, subscribeColdStart } = await freshColdStart();
    const seen = [];
    subscribeColdStart((visible) => seen.push(visible));

    trackRequest();
    await vi.advanceTimersByTimeAsync(4000); // past SLOW_THRESHOLD_MS -- fires /ping
    await vi.advanceTimersByTimeAsync(100); // the mocked /ping resolves almost instantly

    expect(seen).toEqual([false]); // never turned on -- this was just a slow AI call
  });

  it('clears the banner once every request has settled, even after /ping confirmed it', async () => {
    vi.stubGlobal('fetch', vi.fn(() => Promise.resolve({ ok: false, status: 502 })));
    const { trackRequest, subscribeColdStart } = await freshColdStart();
    const seen = [];
    subscribeColdStart((visible) => seen.push(visible));

    const untrack = trackRequest();
    await vi.advanceTimersByTimeAsync(4000);
    await vi.advanceTimersByTimeAsync(100);
    expect(seen).toEqual([false, true]);

    untrack();
    expect(seen).toEqual([false, true, false]);
  });
});
