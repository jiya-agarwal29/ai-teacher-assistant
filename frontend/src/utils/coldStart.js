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
 * back up from sleep. Now a slow request instead fires a real /ping
 * check (deliberately cheap -- see main.py's /ping docstring -- so this
 * never itself wakes a paused Neon branch): only a slow or failing
 * (502/503/network error) /ping means the server is really waking up,
 * and only THAT shows this banner. A merely-slow AI call is left for the
 * feature's own "Thinking..."/"Generating..." indicator to show instead.
 */
const SLOW_THRESHOLD_MS = 4000;
const PING_TIMEOUT_MS = 4000;

// Deliberately duplicated from services/api.js's own API_BASE_URL, rather
// than imported, since api.js itself imports trackRequest from this
// module -- cross-importing back would make the two modules circular.
const API_BASE_URL = import.meta.env.VITE_API_URL || (import.meta.env.DEV ? 'http://127.0.0.1:8000' : undefined);

const listeners = new Set();
let activeRequestCount = 0;
let slowTimer = null;
let bannerVisible = false;

function setBannerVisible(next) {
  if (bannerVisible === next) return;
  bannerVisible = next;
  listeners.forEach((listener) => listener(bannerVisible));
}

/**
 * True only when the backend itself is genuinely slow to respond or
 * unreachable (a real cold start, or it's actually down) -- false for a
 * normal, promptly-answered /ping, which means whatever triggered this
 * check was just a slow AI call or a coincidentally-busy moment, not the
 * server waking up.
 */
async function isServerActuallySlow() {
  if (!API_BASE_URL) return false;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), PING_TIMEOUT_MS);
  try {
    const res = await fetch(`${API_BASE_URL}/ping`, { method: 'GET', signal: controller.signal });
    return !res.ok;
  } catch {
    return true; // timed out, or a network/502/503-level failure
  } finally {
    clearTimeout(timer);
  }
}

/** Call at the start of any request; call the returned function when it settles (success or failure). */
export function trackRequest() {
  activeRequestCount += 1;
  if (!slowTimer) {
    slowTimer = setTimeout(() => {
      slowTimer = null;
      // Only probe (and only show the banner) if something is still in
      // flight once the slow threshold passes -- a request that already
      // finished by then was never slow, and the active count may have
      // dropped to 0 again by the time the /ping check itself resolves.
      if (activeRequestCount === 0) return;
      isServerActuallySlow().then((reallySlow) => {
        if (reallySlow && activeRequestCount > 0) setBannerVisible(true);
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
      setBannerVisible(false);
    }
  };
}

/** For ColdStartBanner: subscribes to visibility changes, returns an unsubscribe function. Calls back immediately with the current value. */
export function subscribeColdStart(listener) {
  listeners.add(listener);
  listener(bannerVisible);
  return () => listeners.delete(listener);
}
