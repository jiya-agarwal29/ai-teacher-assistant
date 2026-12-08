import { describe, it, expect } from 'vitest';
import { formatDate, formatDateShort, formatWeekday, formatDateTime } from './formatDate';

// Fix round 7, item 4: always day-before-month, regardless of the test
// runner's own locale -- a US-style "11/4/2026" for 4 November is exactly
// the bug this fixes, so every assertion below checks the day comes
// first and the month is a text name (never ambiguous numeric M/D).

// Deliberately unzoned ("local time") ISO strings throughout -- so the
// expected day-of-month/weekday is correct regardless of the machine's
// own timezone running this suite, instead of shifting by a UTC offset.

describe('formatDate', () => {
  it('reads day before month, with a text month and the year', () => {
    expect(formatDate('2026-11-04T10:00:00')).toBe('4 Nov 2026');
  });

  it('accepts a Date instance directly', () => {
    expect(formatDate(new Date('2026-01-15T00:00:00'))).toBe('15 Jan 2026');
  });

  it('returns an empty string for null/undefined/invalid input', () => {
    expect(formatDate(null)).toBe('');
    expect(formatDate(undefined)).toBe('');
    expect(formatDate('not a date')).toBe('');
  });
});

describe('formatDateShort', () => {
  it('reads day before month with no year', () => {
    expect(formatDateShort('2026-11-04T10:00:00')).toBe('4 Nov');
  });
});

describe('formatWeekday', () => {
  it('returns the short weekday name', () => {
    // 2026-11-04 is a Wednesday.
    expect(formatWeekday('2026-11-04T00:00:00')).toBe('Wed');
  });
});

describe('formatDateTime', () => {
  it('reads day-before-month date, then a 24-hour time', () => {
    expect(formatDateTime('2026-11-04T14:32:00')).toBe('4 Nov 2026, 14:32');
  });

  it('returns an empty string for missing input', () => {
    expect(formatDateTime(null)).toBe('');
  });
});
