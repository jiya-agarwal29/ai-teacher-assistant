import { describe, it, expect, afterEach } from 'vitest';
import { render, screen, cleanup } from '@testing-library/react';
import QuestionsToReview from './QuestionsToReview';

afterEach(cleanup);

// Fix round 9, item 4: empty slots and level mismatches are two
// different problems with two different fixes -- they must render as
// two separate, clearly-worded groups, not one flat list under a
// description that only makes sense for a level mismatch.

describe('QuestionsToReview', () => {
  it('renders nothing when there are no warnings', () => {
    const { container } = render(<QuestionsToReview warnings={[]} slots={[]} />);
    expect(container).toBeEmptyDOMElement();
  });

  it('groups an empty slot and a level mismatch separately, with distinct headings', () => {
    const warnings = [
      "Section 'A' question 4: couldn't generate a question for this slot.",
      "Section 'B' question 2: classified as Remember, not the intended Understand.",
    ];
    render(<QuestionsToReview warnings={warnings} slots={[]} />);

    expect(screen.getByText('Empty slots (1)')).toBeInTheDocument();
    expect(screen.getByText('Level mismatches (1)')).toBeInTheDocument();
    expect(screen.getByText(/No usable question could be generated/)).toBeInTheDocument();
    expect(screen.getByText(/level checker thinks/)).toBeInTheDocument();
    expect(screen.getByText('Question 4')).toBeInTheDocument();
    expect(screen.getByText('Question 2')).toBeInTheDocument();
  });

  it('only shows the group that actually has warnings', () => {
    const warnings = ["Section 'A' question 1: couldn't generate a question for this slot."];
    render(<QuestionsToReview warnings={warnings} slots={[]} />);

    expect(screen.getByText('Empty slots (1)')).toBeInTheDocument();
    expect(screen.queryByText(/Level mismatches/)).not.toBeInTheDocument();
  });

  it('renders a non-slot warning without a slot link, outside either group', () => {
    const warnings = ['These documents can support about 6 distinct questions, but this paper needs 10.'];
    render(<QuestionsToReview warnings={warnings} slots={[]} />);

    expect(screen.getByText(/can support about 6 distinct questions/)).toBeInTheDocument();
    expect(screen.queryByText(/Empty slots/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Level mismatches/)).not.toBeInTheDocument();
  });
});
