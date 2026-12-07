// Fix round 5, item 11: a 14-question paper taking ~20 minutes with just
// "Generating 4/14" and no reason shown left the teacher unable to tell
// whether it was still working or stuck. These pure helpers turn the
// paper's own timestamps (wait_resume_at / generation_started_at) into
// the two things actually missing -- a countdown for an AI-busy wait, and
// a rough ETA from the pace so far -- kept out of PaperView.jsx so the
// text they produce is unit testable without mounting the whole page.

export function formatWaitCountdown(waitResumeAt, now = new Date()) {
  if (!waitResumeAt) return null;
  const resumeMs = new Date(waitResumeAt).getTime();
  const secondsLeft = Math.ceil((resumeMs - now.getTime()) / 1000);
  if (secondsLeft <= 0) return 'resuming any moment now';
  return `resuming in ${secondsLeft}s`;
}

function formatMinutes(totalSeconds) {
  const minutes = Math.round(totalSeconds / 60);
  if (minutes <= 0) return 'under a minute left';
  if (minutes === 1) return 'about 1 min left';
  return `about ${minutes} min left`;
}

export function estimateTimeRemaining(generationStartedAt, progressDone, progressTotal, now = new Date()) {
  if (!generationStartedAt || !progressDone || !progressTotal || progressDone >= progressTotal) return null;
  const startMs = new Date(generationStartedAt).getTime();
  const elapsedSeconds = (now.getTime() - startMs) / 1000;
  if (elapsedSeconds <= 0) return null;
  const secondsPerQuestion = elapsedSeconds / progressDone;
  const remainingQuestions = progressTotal - progressDone;
  return formatMinutes(secondsPerQuestion * remainingQuestions);
}

// Combines both into the single status line PaperView shows while a
// paper's status is "generating" -- the AI-busy reason (with its own
// countdown) takes priority over the plain progress+ETA line, since it
// explains why progress isn't moving instead of just restating the count.
export function buildGeneratingStatusLine(paper, now = new Date()) {
  if (paper.waiting_for_ai) {
    const countdown = formatWaitCountdown(paper.wait_resume_at, now);
    return countdown
      ? `Waiting for the AI (free plan limit), ${countdown}...`
      : 'Waiting for the AI (free plan limit)...';
  }
  const base = `Writing question ${paper.progress_done} of ${paper.progress_total}`;
  const eta = estimateTimeRemaining(paper.generation_started_at, paper.progress_done, paper.progress_total, now);
  return eta ? `${base} -- ${eta}` : base;
}
