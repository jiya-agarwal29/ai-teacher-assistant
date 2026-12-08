import { describe, it, expect, vi, afterEach } from 'vitest';
import { api } from './api';

// Fix round 7, item 3: a 429/500/502/503 must always read the same plain-
// English way, everywhere in the app, no matter what that endpoint's own
// response body happens to contain (or not contain, as with /login and
// /register's slowapi-default {"error": "..."} body, which has no
// "detail" key at all -- that's exactly how the reported bug, a raw
// "Request failed with status 429" on the login page, happened).

function mockResponse(status, body) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.clear();
});

describe('friendly status messages shared across the app', () => {
  it('turns a 429 with no "detail" key (slowapi\'s default /login shape) into the shared friendly message', async () => {
    vi.stubGlobal('fetch', vi.fn(() => Promise.resolve(mockResponse(429, { error: 'Rate limit exceeded: 5 per 1 minute' }))));

    await expect(api.auth.login('someone', 'wrongpass')).rejects.toThrow(
      'Too many attempts. Please wait a minute and try again.'
    );
  });

  it('turns a 429 WITH a "detail" key (the AI-route shape) into the same shared friendly message', async () => {
    vi.stubGlobal('fetch', vi.fn(() => Promise.resolve(mockResponse(429, { detail: 'Too many requests. Please wait a minute.' }))));

    await expect(api.books.getAll()).rejects.toThrow(
      'Too many attempts. Please wait a minute and try again.'
    );
  });

  it.each([500, 502, 503])('turns a %i into a friendly, non-raw-status message', async (status) => {
    vi.stubGlobal('fetch', vi.fn(() => Promise.resolve(mockResponse(status, { detail: 'some backend internals' }))));

    try {
      await api.books.getAll();
      throw new Error('expected a rejection');
    } catch (err) {
      expect(err.message).not.toMatch(/status \d+/);
      expect(err.message.toLowerCase()).toMatch(/try again/);
      expect(err.status).toBe(status);
    }
  });

  it('leaves an unmapped status (e.g. 404) showing the backend\'s own detail, unchanged', async () => {
    vi.stubGlobal('fetch', vi.fn(() => Promise.resolve(mockResponse(404, { detail: 'Book not found' }))));

    await expect(api.books.getAll()).rejects.toThrow('Book not found');
  });

  it('still reports a genuine network failure as a connectivity error, not a status message', async () => {
    vi.stubGlobal('fetch', vi.fn(() => Promise.reject(new Error('fetch failed'))));

    await expect(api.books.getAll()).rejects.toThrow(/connect to backend server/i);
  });
});
