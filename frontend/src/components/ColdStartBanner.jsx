import { useEffect, useState } from 'react';
import { Loader2, RefreshCw } from 'lucide-react';
import { subscribeColdStart, retryConnection } from '../utils/coldStart';

/**
 * Phase 7C item 8: Render's free plan sleeps the backend after a period of
 * no traffic, so the *first* request after that can take up to roughly a
 * minute instead of the usual sub-second response. Shown whenever any
 * in-flight request (see utils/coldStart.js, wired into every api.js call
 * site) has been running for more than 4s, and hidden again the moment it
 * settles -- mounted once at the top of App.jsx so it's visible on every
 * page, including Login (the most likely place to hit a cold start).
 *
 * Fix round 8, item 2: 'waking' (a real cold start -- the server answered
 * a patient retry, just slowly) and 'trouble' (even the patient retry got
 * nothing -- a real connectivity problem, not just sleep) now show
 * different wording; 'trouble' also offers a Retry button, since it won't
 * clear itself the way 'waking' does once the slow request finally lands.
 */
export default function ColdStartBanner() {
  const [state, setState] = useState('hidden');
  const [retrying, setRetrying] = useState(false);

  useEffect(() => subscribeColdStart(setState), []);

  if (state === 'hidden') return null;

  const handleRetry = async () => {
    setRetrying(true);
    try {
      await retryConnection();
    } finally {
      setRetrying(false);
    }
  };

  return (
    <div
      role="status"
      className="fixed top-0 inset-x-0 z-[200] flex items-center justify-center gap-2 bg-amber-500 text-amber-950 text-xs font-semibold px-4 py-2 shadow-md print:hidden"
    >
      <Loader2 size={14} className={`shrink-0 ${retrying ? 'animate-spin' : state === 'waking' ? 'animate-spin' : ''}`} />
      {state === 'waking' ? (
        <span>Waking up the server — the free plan sleeps when unused, this can take up to a minute.</span>
      ) : (
        <>
          <span>Having trouble connecting. Please check your connection.</span>
          <button
            type="button"
            onClick={handleRetry}
            disabled={retrying}
            className="flex items-center gap-1 rounded-full bg-amber-950/10 hover:bg-amber-950/20 px-2 py-0.5 font-bold disabled:opacity-60"
          >
            <RefreshCw size={12} className={retrying ? 'animate-spin' : ''} />
            Retry
          </button>
        </>
      )}
    </div>
  );
}
