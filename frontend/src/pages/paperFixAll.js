// Fix round 5, item 10: "Fix all problems" used to stop at the first
// slot that failed to regenerate and report "Stopped after 0 of N",
// even when the rest of the flagged slots were perfectly fixable. These
// two pure helpers (label + summary text) are kept out of PaperView.jsx
// so the actual reporting behaviour is unit testable without mounting
// the whole page.

export function slotDisplayLabel(slot) {
  return `Q${slot.number}${slot.option ? ` (${slot.option})` : ''}`;
}

export function buildFixAllSummary(fixedCount, failures) {
  if (failures.length === 0) return '';
  const detail = failures.map((f) => `${slotDisplayLabel(f.slot)}: ${f.reason}`).join(' | ');
  return `${fixedCount} fixed, ${failures.length} still flagged -- ${detail}`;
}
