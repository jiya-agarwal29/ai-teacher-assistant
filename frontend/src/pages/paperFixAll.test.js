import { describe, it, expect } from 'vitest';
import { slotDisplayLabel, buildFixAllSummary } from './paperFixAll';

describe('slotDisplayLabel', () => {
  it('labels a plain slot by its number', () => {
    expect(slotDisplayLabel({ number: 3, option: null })).toBe('Q3');
  });

  it('includes the either/or option when the slot has one', () => {
    expect(slotDisplayLabel({ number: 5, option: 'b' })).toBe('Q5 (b)');
  });
});

describe('buildFixAllSummary', () => {
  it('returns an empty string when nothing failed', () => {
    expect(buildFixAllSummary(5, [])).toBe('');
  });

  it('reports how many were fixed vs still flagged, with a reason for each failure', () => {
    const failures = [
      { slot: { number: 2, option: null }, reason: 'AI service is busy. Please try again in a minute.' },
      { slot: { number: 4, option: 'a' }, reason: "Couldn't write a question for this slot: not grounded in the slot's document." },
    ];
    const summary = buildFixAllSummary(3, failures);
    expect(summary).toContain('3 fixed, 2 still flagged');
    expect(summary).toContain('Q2: AI service is busy. Please try again in a minute.');
    expect(summary).toContain("Q4 (a): Couldn't write a question for this slot: not grounded in the slot's document.");
  });

  it('tries every flagged slot rather than stopping at the first failure', () => {
    // Regression guard for the old "Stopped after 0 of N" bug: a failure
    // on the very first slot must still let every other slot's outcome
    // show up in the summary, not just the first one.
    const failures = [
      { slot: { number: 1, option: null }, reason: 'first reason' },
      { slot: { number: 2, option: null }, reason: 'second reason' },
      { slot: { number: 3, option: null }, reason: 'third reason' },
    ];
    const summary = buildFixAllSummary(0, failures);
    expect(summary).toContain('0 fixed, 3 still flagged');
    expect(summary).toContain('Q1: first reason');
    expect(summary).toContain('Q2: second reason');
    expect(summary).toContain('Q3: third reason');
  });
});
