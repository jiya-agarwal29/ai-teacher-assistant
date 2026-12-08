/**
 * One shared date formatter, used everywhere a date is shown (papers
 * list, documents, analytics, chats) -- Fix round 7, item 4. Every date
 * here always reads day-before-month ("4 Nov 2026"), never the ambiguous
 * US-style numeric "11/4/2026" a bare `.toLocaleDateString()` (or
 * `.toLocaleString()`) produces when the viewer's own browser/OS happens
 * to be set to a US locale.
 *
 * Deliberately pinned to 'en-GB' rather than `undefined` (the viewer's
 * own locale) -- `undefined` is exactly what caused the bug this fixes,
 * since it follows THEIR locale instead of this app's own day-before-
 * month convention. 'en-GB' is used purely for its date ordering; it has
 * no bearing on anything else (numbers, currency, ...) since this module
 * only ever formats dates.
 */
const DATE_LOCALE = 'en-GB';

function toValidDate(input) {
  if (!input) return null;
  const date = input instanceof Date ? input : new Date(input);
  return Number.isNaN(date.getTime()) ? null : date;
}

/** "4 Nov 2026" */
export function formatDate(input) {
  const date = toValidDate(input);
  if (!date) return '';
  return new Intl.DateTimeFormat(DATE_LOCALE, { day: 'numeric', month: 'short', year: 'numeric' }).format(date);
}

/** "4 Nov" -- no year, for compact contexts like a chart axis label. */
export function formatDateShort(input) {
  const date = toValidDate(input);
  if (!date) return '';
  return new Intl.DateTimeFormat(DATE_LOCALE, { day: 'numeric', month: 'short' }).format(date);
}

/** "Tue" -- weekday only, e.g. a 7-day chart's x-axis. */
export function formatWeekday(input) {
  const date = toValidDate(input);
  if (!date) return '';
  return new Intl.DateTimeFormat(DATE_LOCALE, { weekday: 'short' }).format(date);
}

/** "4 Nov 2026, 14:32" -- date + 24-hour time, for a "last updated" style field. */
export function formatDateTime(input) {
  const date = toValidDate(input);
  if (!date) return '';
  const timePart = new Intl.DateTimeFormat(DATE_LOCALE, { hour: '2-digit', minute: '2-digit', hour12: false }).format(date);
  return `${formatDate(date)}, ${timePart}`;
}
