import { describe, it, expect } from 'vitest';
import { formatWaitCountdown, estimateTimeRemaining, buildGeneratingStatusLine } from './paperProgress';

describe('formatWaitCountdown', () => {
  it('returns null when there is no wait in progress', () => {
    expect(formatWaitCountdown(null)).toBeNull();
  });

  it('counts down the seconds until wait_resume_at', () => {
    const now = new Date('2026-01-01T00:00:00Z');
    const resumeAt = new Date('2026-01-01T00:00:40Z').toISOString();
    expect(formatWaitCountdown(resumeAt, now)).toBe('resuming in 40s');
  });

  it('floors at "any moment now" once the resume time has passed', () => {
    const now = new Date('2026-01-01T00:01:00Z');
    const resumeAt = new Date('2026-01-01T00:00:40Z').toISOString();
    expect(formatWaitCountdown(resumeAt, now)).toBe('resuming any moment now');
  });
});

describe('estimateTimeRemaining', () => {
  it('returns null with no progress yet (nothing to pace from)', () => {
    const now = new Date('2026-01-01T00:05:00Z');
    const startedAt = new Date('2026-01-01T00:00:00Z').toISOString();
    expect(estimateTimeRemaining(startedAt, 0, 14, now)).toBeNull();
  });

  it('returns null once every question is done', () => {
    const now = new Date('2026-01-01T00:05:00Z');
    const startedAt = new Date('2026-01-01T00:00:00Z').toISOString();
    expect(estimateTimeRemaining(startedAt, 14, 14, now)).toBeNull();
  });

  it('extrapolates remaining time from the pace so far', () => {
    // 4 questions in 2 minutes = 30s/question; 10 left -> 300s = 5 min.
    const now = new Date('2026-01-01T00:02:00Z');
    const startedAt = new Date('2026-01-01T00:00:00Z').toISOString();
    expect(estimateTimeRemaining(startedAt, 4, 14, now)).toBe('about 5 min left');
  });

  it('shows "under a minute left" for a short remaining estimate', () => {
    const now = new Date('2026-01-01T00:00:10Z');
    const startedAt = new Date('2026-01-01T00:00:00Z').toISOString();
    expect(estimateTimeRemaining(startedAt, 9, 10, now)).toBe('under a minute left');
  });
});

describe('buildGeneratingStatusLine', () => {
  it('explains an AI-busy wait with its own countdown, ahead of the plain progress line', () => {
    const now = new Date('2026-01-01T00:00:00Z');
    const paper = {
      waiting_for_ai: true,
      wait_resume_at: new Date('2026-01-01T00:00:40Z').toISOString(),
      progress_done: 4,
      progress_total: 14,
    };
    expect(buildGeneratingStatusLine(paper, now)).toBe('Waiting for the AI (free plan limit), resuming in 40s...');
  });

  it('shows plain progress plus an ETA when not waiting on the AI', () => {
    const now = new Date('2026-01-01T00:02:00Z');
    const paper = {
      waiting_for_ai: false,
      wait_resume_at: null,
      generation_started_at: new Date('2026-01-01T00:00:00Z').toISOString(),
      progress_done: 4,
      progress_total: 14,
    };
    expect(buildGeneratingStatusLine(paper, now)).toBe('Writing question 4 of 14 -- about 5 min left');
  });

  it('falls back to the plain progress line with no ETA when there is nothing to pace from', () => {
    const paper = {
      waiting_for_ai: false,
      wait_resume_at: null,
      generation_started_at: null,
      progress_done: 0,
      progress_total: 14,
    };
    expect(buildGeneratingStatusLine(paper)).toBe('Writing question 0 of 14');
  });
});
