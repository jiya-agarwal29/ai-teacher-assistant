/**
 * Tracks in-flight API requests so a slow one (Render's free plan spins the
 * backend back up from sleep, which can take the better part of a minute)
 * can show a "waking up" banner -- Phase 7C item 8. This only times
 * requests the app is making anyway; it never sends an extra ping/probe
 * request of its own, EXCEPT the one-off /ping check below, which only
 * fires once something has already gone slow (Fix round 7, item 2b).
 *
 * Deliberately a plain module (not React state) so every call site in
 * api.js -- the shared request() helper and the handful of manual
 * fetch()/XHR calls for blobs/uploads -- can report in with no React
 * context available. ColdStartBanner subscribes to re-render on change.
 *
 * Fix round 7, item 2b: a slow request used to show "Waking up the
 * server" unconditionally -- including a slow AI action (Gemini can
 * genuinely take several seconds) or an unrelated page load that just
 * happened to be slow while a paper-generation job was running, neither
 * of which has anything to do with Render actually spinning the backend
 * back up from sleep.
 *
 * Fix round 8, item 2: a single "is it slow" probe can't tell a real cold
 * start (the server is reachable, just slow to answer the very first
 * ping) apart from a genuine connectivity problem (the server never
 * answers at all, even after a generous wait -- e.g. the frontend itself
 * has a stuck/exhausted connection, see round 8 item 1). So the state is
 * now one of three: 'hidden', 'waking' (a quick /ping failed, but a much
 * more patient retry succeeded -- a real cold start) or 'trouble' (even
 * the patient retry never got a response -- something's actually wrong,
 * not just asleep). Only 'waking' uses the "waking up" wording; 'trouble'
 * shows a different message with a Retry button (ColdStartBanner.jsx).
 */
const SLOW_THRESHOLD_MS = 4000;
const PING_TIMEOUT_MS = 4000;
// Render's free plan can take up to roughly a minute to answer the very
// first request after sleeping -- this is the patient second attempt's
// own budget, only ever reached after the fast PING_TIMEOUT_MS attempt
// above has already failed.
const WAKING_PING_TIMEOUT_MS = 45000;

// Deliberately duplicated from services/api.js's own API_BASE_URL, rather
// than imported, since api.js itself imports trackRequest from this
// module -- cross-importing back would make the two modules circular.
const API_BASE_URL = import.meta.env.VITE_API_URL || (import.meta.env.DEV ? 'http://127.0.0.1:8000' : undefined);

const listeners = new Set();
let activeRequestCount = 0;
let slowTimer = null;
let bannerState = 'hidden'; // 'hidden' | 'waking' | 'trouble'

function setBannerState(next) {
  if (bannerState === next) return;
  bannerState = next;
  listeners.forEach((listener) => listener(bannerState));
}

/** True if /ping answers with an ok response within `timeoutMs`; false on any timeout/network/non-ok failure. */
async function pingOnce(timeoutMs) {
  if (!API_BASE_URL) return false;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(`${API_BASE_URL}/ping`, { method: 'GET', signal: controller.signal });
    return res.ok;
  } catch {
    return false;
  } finally {
    clearTimeout(timer);
  }
}

/**
 * 'ok' -- /ping answered promptly; whatever triggered this check was just
 * a slow AI call or a coincidentally-busy moment, not the server waking
 * up or a connectivity problem.
 * 'waking' -- the fast ping failed, but a far more patient retry got a
 * real answer: a genuine cold start, just one that needed the extra time.
 * 'trouble' -- even the patient retry never got an answer: the server
 * isn't just asleep, something is actually wrong (or unreachable).
 */
async function probeServerState() {
  if (await pingOnce(PING_TIMEOUT_MS)) return 'ok';
  return (await pingOnce(WAKING_PING_TIMEOUT_MS)) ? 'waking' : 'trouble';
}

/** Call at the start of any request; call the returned function when it settles (success or failure). */
export function trackRequest() {
  activeRequestCount += 1;
  if (!slowTimer) {
    slowTimer = setTimeout(() => {
      slowTimer = null;
      // Only probe (and only show a banner) if something is still in
      // flight once the slow threshold passes -- a request that already
      // finished by then was never slow, and the active count may have
      // dropped to 0 again by the time the probe itself resolves.
      if (activeRequestCount === 0) return;
      probeServerState().then((result) => {
        if (result === 'ok') return;
        if (activeRequestCount > 0) setBannerState(result);
      });
    }, SLOW_THRESHOLD_MS);
  }

  let settled = false;
  return function untrackRequest() {
    if (settled) return;
    settled = true;
    activeRequestCount = Math.max(0, activeRequestCount - 1);
    if (activeRequestCount === 0) {
      if (slowTimer) {
        clearTimeout(slowTimer);
        slowTimer = null;
      }
      // 'waking' resolves itself -- the slow request came back, so the
      // server clearly finished waking up. 'trouble' is a real problem,
      // not tied to any one request's lifetime, so it stays shown (with
      // its own Retry button) until a probe actually confirms the server
      // is reachable again.
      if (bannerState === 'waking') setBannerState('hidden');
    }
  };
}

/** For ColdStartBanner's Retry button: re-probes right now and updates the banner immediately. Returns the new state. */
export async function retryConnection() {
  const result = await probeServerState();
  setBannerState(result === 'ok' ? 'hidden' : result);
  return result;
}

/** For ColdStartBanner: subscribes to state changes, returns an unsubscribe function. Calls back immediately with the current value. */
export function subscribeColdStart(listener) {
  listeners.add(listener);
  listener(bannerState);
  return () => listeners.delete(listener);
}
