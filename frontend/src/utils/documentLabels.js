// Fix round 8, item 7: .pptx/.ppt files are decks of slides, not paginated
// documents, so every place that shows a page count or "p. N" source
// reference for a book switches to "slide"/"slides" wording when the
// book's own filename (Book.name is the original uploaded filename,
// extension included -- see backend/models.py) says so.
const PPTX_EXTENSION_PATTERN = /\.pptx?$/i;
const WORD_EXTENSION_PATTERN = /\.docx?$/i;

export function isPptxBook(bookName) {
  return PPTX_EXTENSION_PATTERN.test(bookName || '');
}

// Fix round 8, item 8: Word files have no browser preview either (same
// "can't be previewed" fallback as PPT in DocumentView.jsx's Original tab).
export function hasNoBrowserPreview(bookName) {
  return PPTX_EXTENSION_PATTERN.test(bookName || '') || WORD_EXTENSION_PATTERN.test(bookName || '');
}

/** "p.9" or "slide 9" -- for inline source citations (chat/quiz/question bank/papers). */
export function pageRefLabel(bookName, pageNumber) {
  return isPptxBook(bookName) ? `slide ${pageNumber}` : `p.${pageNumber}`;
}
