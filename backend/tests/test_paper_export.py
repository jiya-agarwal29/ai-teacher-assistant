"""
Tests for paper_export.py's build_docx() -- pure, no DB/app needed. Each
test hands it a hand-built dict shaped exactly like main.py's
_paper_detail() return value, then reads the generated .docx back with
python-docx to check its text.
"""
import pytest
from docx import Document

import paper_export


def _question(
    question_id, q_type, level, text, correct_answer, marks, marking_scheme,
    options=None, book_name="CN Notes.docx", page_number=1, bloom_check="verified", detected_level=None
):
    return {
        "question_id": question_id, "topic": "networking", "type": q_type,
        "bloom_level": level, "bloom_label": level.title(), "bloom_check": bloom_check,
        "detected_level": detected_level, "question": text, "options": options,
        "correct_answer": correct_answer, "explanation": "An explanation.",
        "marks": marks, "marking_scheme": marking_scheme,
        "created_at": "2026-01-01T00:00:00",
        "source": {"book_name": book_name, "page_number": page_number},
    }


def _mock_paper():
    return {
        "title": "Mid-Sem Mock Paper",
        "subject": "Networks",
        "status": "ready",
        "pattern": {
            "duration_minutes": 120,
            "sections": [
                {
                    "key": "A", "title": "Section A", "instructions": "Answer all questions.",
                    "marks_each": 2, "num_questions": 2, "choice": "none", "attempt": None
                },
                {
                    "key": "B", "title": "Section B", "instructions": "Answer EITHER (a) OR (b) for each question.",
                    "marks_each": 10, "num_questions": 1, "choice": "either_or", "attempt": None
                },
            ],
        },
        "blueprint_target": {
            "remember": 2.0, "understand": 2.0, "apply": 0, "analyze": 10.0, "evaluate": 0, "create": 0
        },
        "blueprint_planned": {
            "by_level": {"remember": 2, "understand": 2, "apply": 0, "analyze": 10, "evaluate": 0, "create": 0},
            "by_unit": {"1": 2, "2": 12},
            "by_unit_options_only": {"2": 10},
        },
        "blueprint_actual": {
            "by_level": {"remember": 2, "understand": 0, "apply": 0, "analyze": 10, "evaluate": 0, "create": 0},
            "by_unit": {"1": 2, "2": 10},
            "by_unit_options_only": {"2": 10},
        },
        "warnings": ["Section 'B' question 3 (b): classified as Evaluate, not the intended Analyze."],
        "slots": [
            {
                "id": 1, "section": "A", "number": "1", "option": None, "marks": 2,
                "bloom_level": "remember", "book_id": 1,
                "question": _question(
                    101, "mcq", "remember", "What does CRC stand for?", "A", 2,
                    [{"point": "Identifies Cyclic Redundancy Check", "marks": 2}],
                    options=["Cyclic Redundancy Check", "Code Redundancy Check", "Cyclic Record Check", "Cyclic Reliability Check"],
                ),
            },
            {
                "id": 2, "section": "A", "number": "2", "option": None, "marks": 2,
                "bloom_level": "understand", "book_id": 1, "question": None
            },
            {
                "id": 3, "section": "B", "number": "3", "option": "a", "marks": 10,
                "bloom_level": "analyze", "book_id": 2,
                "question": _question(
                    102, "long_answer", "analyze", "Compare TCP and UDP.", "TCP is reliable; UDP is not.", 10,
                    [{"point": "TCP reliability", "marks": 5}, {"point": "UDP simplicity", "marks": 5}],
                    book_name="NS Notes.pdf", page_number=2,
                ),
            },
            {
                "id": 4, "section": "B", "number": "3", "option": "b", "marks": 10,
                "bloom_level": "analyze", "book_id": 2,
                "question": _question(
                    103, "scenario", "analyze", "Examine firewall placement in the topology.",
                    "Place the firewall after the edge router.", 10,
                    [{"point": "Correct placement", "marks": 10}],
                    book_name="NS Notes.pdf", page_number=3,
                    bloom_check="flagged", detected_level="evaluate",
                ),
            },
        ],
    }


def _docx_text(buffer):
    doc = Document(buffer)
    parts = [p.text for p in doc.paragraphs]
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                parts.append(cell.text)
    return "\n".join(parts)


def _paragraph_containing(buffer, text):
    """The first paragraph whose own text contains `text` -- for checking paragraph_format properties."""
    doc = Document(buffer)
    for p in doc.paragraphs:
        if text in p.text:
            return p
    raise AssertionError(f"No paragraph contains {text!r}")


@pytest.mark.parametrize("kind", paper_export.EXPORT_KINDS)
def test_build_docx_does_not_raise(kind):
    buffer = paper_export.build_docx(_mock_paper(), kind)
    assert buffer.getbuffer().nbytes > 0


def test_unknown_kind_raises_value_error():
    with pytest.raises(ValueError):
        paper_export.build_docx(_mock_paper(), "bogus")


def test_student_copy_has_no_level_names_document_tags_or_answers():
    text = _docx_text(paper_export.build_docx(_mock_paper(), "student"))
    assert "Remember" not in text
    assert "Analyze" not in text
    assert "marking scheme" not in text.lower()
    assert "CN Notes.docx" not in text
    assert "NS Notes.pdf" not in text
    # Free-text correct answers must never appear in the student copy.
    assert "TCP is reliable; UDP is not." not in text
    assert "Place the firewall after the edge router." not in text
    # Header basics are present.
    assert "Mid-Sem Mock Paper" in text
    assert "Networks" in text
    assert "Max Marks: 14" in text
    assert "Duration: 2 hours" in text
    assert "Roll No." in text


def test_student_copy_shows_mcq_options_lettered():
    text = _docx_text(paper_export.build_docx(_mock_paper(), "student"))
    assert "A. Cyclic Redundancy Check" in text
    assert "B. Code Redundancy Check" in text
    assert "C. Cyclic Record Check" in text
    assert "D. Cyclic Reliability Check" in text


def test_either_or_shows_both_options_with_a_b_labels():
    text = _docx_text(paper_export.build_docx(_mock_paper(), "student"))
    assert "Answer EITHER (a) OR (b)" in text
    assert "(a)" in text
    assert "(b)" in text
    assert "Compare TCP and UDP." in text
    assert "Examine firewall placement in the topology." in text


# -----------------------------
# FIX ROUND 6, ITEM 1: a question's text/options/teacher-tag never get
# split across a page break, and a heading always stays with what
# follows it.
# -----------------------------
@pytest.mark.parametrize("kind", paper_export.EXPORT_KINDS)
def test_mcq_question_and_its_options_keep_together_and_with_next(kind):
    buffer = paper_export.build_docx(_mock_paper(), kind)
    if kind == "answer_key":
        question_p = _paragraph_containing(buffer, "A. Cyclic Redundancy Check")
        assert question_p.paragraph_format.keep_together is True
        return
    question_p = _paragraph_containing(buffer, "What does CRC stand for?")
    assert question_p.paragraph_format.keep_together is True
    assert question_p.paragraph_format.keep_with_next is True
    option_a_p = _paragraph_containing(buffer, "A. Cyclic Redundancy Check")
    assert option_a_p.paragraph_format.keep_together is True
    # The LAST option of this question has nothing a tag/spacer would
    # need gluing to in the student copy -- it still keeps_together, but
    # must not be forced to keep_with_next (that would wrongly glue it to
    # the NEXT, unrelated question).
    option_d_p = _paragraph_containing(buffer, "D. Cyclic Reliability Check")
    assert option_d_p.paragraph_format.keep_together is True
    if kind == "student":
        assert option_d_p.paragraph_format.keep_with_next is not True


def test_teacher_tag_keeps_together_with_its_question_and_options():
    buffer = paper_export.build_docx(_mock_paper(), "teacher")
    option_d_p = _paragraph_containing(buffer, "D. Cyclic Reliability Check")
    # The teacher tag line follows the last option -- the option must now
    # keep_with_next (something DOES follow it: the tag), and the tag
    # itself is the true end of the block (keep_together only).
    assert option_d_p.paragraph_format.keep_with_next is True
    tag_p = _paragraph_containing(buffer, "· Remember ·")
    assert tag_p.paragraph_format.keep_together is True


def test_either_or_heading_keeps_with_next_option_a():
    text_buffer = paper_export.build_docx(_mock_paper(), "student")
    heading_p = _paragraph_containing(text_buffer, "Answer EITHER (a) OR (b)")
    assert heading_p.paragraph_format.keep_with_next is True


def test_section_heading_and_instructions_keep_with_next():
    buffer = paper_export.build_docx(_mock_paper(), "student")
    doc = Document(buffer)
    heading_p = next(p for p in doc.paragraphs if p.text == "Section A")
    assert heading_p.paragraph_format.keep_with_next is True
    instr_p = _paragraph_containing(buffer, "Answer all questions.")
    assert instr_p.paragraph_format.keep_with_next is True


def test_answer_key_marking_scheme_points_keep_together_with_their_question():
    buffer = paper_export.build_docx(_mock_paper(), "answer_key")
    answer_p = _paragraph_containing(buffer, "Identifies Cyclic Redundancy Check")
    # This is both the question's own answer text paragraph AND where the
    # marking scheme bullet text landed in this mock (single-point
    # scheme) -- either way it must keep_together.
    assert answer_p.paragraph_format.keep_together is True


def test_teacher_copy_has_tags_and_blueprint():
    text = _docx_text(paper_export.build_docx(_mock_paper(), "teacher"))
    assert "Remember" in text
    assert "Analyze" in text
    assert "CN Notes" in text
    assert "NS Notes" in text
    assert "Blueprint" in text
    assert "Marks by Bloom's level" in text
    assert "Marks by document" in text
    assert "classified as Evaluate" in text  # paper-level warning included


# -----------------------------
# FIX ROUND 6, ITEM 5: "Marks by document" counts both either_or options
# fairly -- the unanswered option's marks are shown separately, not
# dropped entirely.
# -----------------------------
def test_marks_by_document_shows_the_either_or_options_only_marks_too():
    text = _docx_text(paper_export.build_docx(_mock_paper(), "teacher"))
    # Document 2 (NS Notes) is used by both options of the either_or
    # pair -- 10 marks score (option a) + 10 more sitting in option b.
    assert "10 + 10 in options" in text


def test_marks_by_document_omits_the_options_suffix_with_no_either_or_use():
    paper = _mock_paper()
    paper["blueprint_actual"]["by_unit_options_only"] = {}
    text = _docx_text(paper_export.build_docx(paper, "teacher"))
    assert "in options" not in text


def test_marks_by_document_includes_a_document_used_only_as_an_option():
    # A document that ONLY ever appears as an either_or's unanswered
    # option would show 0 marks in by_unit alone -- it must still show up
    # in the table (not silently vanish) with its options-only marks.
    paper = _mock_paper()
    paper["blueprint_actual"]["by_unit"] = {"1": 2}
    paper["blueprint_actual"]["by_unit_options_only"] = {"3": 10}
    text = _docx_text(paper_export.build_docx(paper, "teacher"))
    assert "0 + 10 in options" in text


def test_empty_slot_shows_question_missing_in_teacher_and_answer_key():
    for kind in ("teacher", "answer_key"):
        text = _docx_text(paper_export.build_docx(_mock_paper(), kind))
        assert "[Question missing]" in text


def test_student_copy_also_shows_question_missing_placeholder():
    # build_docx itself never blocks on a gap -- only the export route
    # decides whether a gap should 409 instead of calling this at all.
    text = _docx_text(paper_export.build_docx(_mock_paper(), "student"))
    assert "[Question missing]" in text


def test_answer_key_has_every_question_and_scheme_point():
    text = _docx_text(paper_export.build_docx(_mock_paper(), "answer_key"))
    assert "Answer Key" in text
    assert "A. Cyclic Redundancy Check" in text
    assert "Identifies Cyclic Redundancy Check (2)" in text
    assert "TCP reliability (5)" in text
    assert "UDP simplicity (5)" in text
    assert "Correct placement (10)" in text


# -----------------------------
# FIX ROUND 6, ITEM 2: no Name/Roll No. lines on the answer key, and its
# answers are grouped under the SAME section headings as the paper.
# -----------------------------
def test_answer_key_has_no_name_roll_line():
    text = _docx_text(paper_export.build_docx(_mock_paper(), "answer_key"))
    assert "Roll No." not in text
    assert "Name:" not in text


def test_student_and_teacher_copies_still_have_the_name_roll_line():
    for kind in ("student", "teacher"):
        text = _docx_text(paper_export.build_docx(_mock_paper(), kind))
        assert "Roll No." in text


def test_answer_key_groups_answers_under_section_headings():
    doc_text_lines = _docx_text(paper_export.build_docx(_mock_paper(), "answer_key")).split("\n")
    section_a_idx = doc_text_lines.index("Section A")
    section_b_idx = doc_text_lines.index("Section B")
    assert section_a_idx < section_b_idx
    # Question 1's answer appears after the "Section A" heading and
    # before "Section B" starts.
    q1_idx = next(i for i, line in enumerate(doc_text_lines) if line.startswith("1. "))
    q3_idx = next(i for i, line in enumerate(doc_text_lines) if line.startswith("3 (a). "))
    assert section_a_idx < q1_idx < section_b_idx
    assert section_b_idx < q3_idx


def test_true_false_answer_key_shows_true_or_false_word():
    paper = _mock_paper()
    paper["slots"][0]["question"]["type"] = "true_false"
    paper["slots"][0]["question"]["options"] = ["True", "False"]
    paper["slots"][0]["question"]["correct_answer"] = "B"
    text = _docx_text(paper_export.build_docx(paper, "answer_key"))
    assert "False" in text


# -----------------------------
# Phase 5E EXTRA: total_marks (not marks_on_paper), duration wording,
# document names without their file extension
# -----------------------------
def test_header_shows_total_marks_not_marks_on_paper_for_any_n_sections():
    # mid_sem_50-style "attempt any 2 of 3" section: a student only ever
    # answers 2 * 5 = 10 marks, not the 15 marks printed on the page.
    paper = {
        "title": "Any-N Test Paper", "subject": None, "status": "ready",
        "pattern": {
            "duration_minutes": 60,
            "sections": [
                {
                    "key": "A", "title": "Section A", "instructions": "Attempt any 2 of the following 3 questions.",
                    "marks_each": 5, "num_questions": 3, "choice": "any_n", "attempt": 2
                },
            ],
        },
        "blueprint_target": {}, "blueprint_actual": {"by_level": {}, "by_unit": {}}, "warnings": [],
        "slots": [
            {
                "id": n, "section": "A", "number": str(n), "option": None, "marks": 5,
                "bloom_level": "remember", "book_id": 1,
                "question": _question(n, "short_answer", "remember", f"Question {n} text", f"Answer {n}", 5,
                                       [{"point": "x", "marks": 5}])
            }
            for n in (1, 2, 3)
        ],
    }
    text = _docx_text(paper_export.build_docx(paper, "student"))
    assert "Max Marks: 10" in text  # attempt(2) * marks_each(5), not 3 * 5 = 15

    # The teacher copy's blueprint page may still show the 15-mark
    # "marks on paper" figure, explicitly labelled against the 10 a
    # student actually answers (Phase 5 fixes from browser testing).
    teacher_text = _docx_text(paper_export.build_docx(paper, "teacher"))
    assert "Marks printed on paper: 15 (students answer 10)" in teacher_text


@pytest.mark.parametrize("minutes,expected", [(120, "2 hours"), (90, "1 hour 30 minutes"), (60, "1 hour"), (45, "45 minutes")])
def test_duration_is_worded_not_raw_minutes(minutes, expected):
    paper = _mock_paper()
    paper["pattern"]["duration_minutes"] = minutes
    text = _docx_text(paper_export.build_docx(paper, "student"))
    assert f"Duration: {expected}" in text


def test_teacher_blueprint_shows_target_planned_actual_percentages_and_caveat():
    # Phase 5 fixes from browser testing, item 2: the blueprint's main
    # numbers are target/planned/actual PERCENTAGES of the paper (marks
    # on paper = 14 here), with the exact marks as secondary detail, plus
    # a line explaining why an exact percentage match isn't always possible.
    text = _docx_text(paper_export.build_docx(_mock_paper(), "teacher"))
    assert "Target" in text and "Planned" in text and "Actual" in text
    assert "14%" in text   # remember and understand: 2 of 14 marks each
    assert "71%" in text   # analyze: 10 of 14 marks
    assert "2 of 14 printed marks" in text
    assert "10 of 14 printed marks" in text
    assert "Exact match isn't always possible because each question is worth fixed marks" in text


def test_teacher_tags_show_document_name_without_extension():
    text = _docx_text(paper_export.build_docx(_mock_paper(), "teacher"))
    assert "CN Notes ·" in text or "· CN Notes]" in text
    assert "CN Notes.docx" not in text
    assert "NS Notes.pdf" not in text


# -----------------------------
# FIX ROUND 6, ITEM 3: instructions fit the paper type, and marks are
# never pluralized wrong ("1 marks").
# -----------------------------
def _mcq_paper():
    return {
        "title": "MCQ Quiz", "subject": None, "status": "ready",
        "pattern": {
            "duration_minutes": 30, "paper_kind": "mcq",
            "sections": [
                {
                    "key": "A", "title": "Section A", "instructions": "Choose the correct option for each question.",
                    "marks_each": 1, "num_questions": 2, "choice": "none", "attempt": None
                },
            ],
        },
        "blueprint_target": {}, "blueprint_actual": {"by_level": {}, "by_unit": {}}, "warnings": [],
        "slots": [
            {
                "id": 1, "section": "A", "number": "1", "option": None, "marks": 1,
                "bloom_level": "remember", "book_id": 1,
                "question": _question(
                    1, "mcq", "remember", "Which protocol is connectionless?", "B", 1,
                    [{"point": "UDP is connectionless", "marks": 1}],
                    options=["TCP", "UDP", "FTP", "SSH"],
                ),
            },
            {
                "id": 2, "section": "A", "number": "2", "option": None, "marks": 1,
                "bloom_level": "understand", "book_id": 1, "question": None,
            },
        ],
    }


def test_mcq_paper_gets_mcq_instructions_not_written_paper_wording():
    text = _docx_text(paper_export.build_docx(_mcq_paper(), "student"))
    assert "Choose one correct option for each question" in text
    assert "Write your answers in the space provided" not in text


def test_written_paper_keeps_the_original_general_instructions():
    text = _docx_text(paper_export.build_docx(_mock_paper(), "student"))
    assert "Write your answers in the space provided" in text


def test_one_mark_question_shows_singular_mark_in_teacher_tag():
    text = _docx_text(paper_export.build_docx(_mcq_paper(), "teacher"))
    assert "1 mark ·" in text
    assert "1 marks" not in text


def test_blueprint_note_uses_the_mcq_papers_real_one_mark_value():
    text = _docx_text(paper_export.build_docx(_mcq_paper(), "teacher"))
    assert "worth fixed marks (1 mark)" in text
    assert "(2, 5 or 10)" not in text


def test_blueprint_note_lists_distinct_mark_values_for_a_mixed_paper():
    text = _docx_text(paper_export.build_docx(_mock_paper(), "teacher"))
    # _mock_paper() has sections worth 2 and 10 marks each.
    assert "worth fixed marks (2 or 10 marks)" in text


# -----------------------------
# FIX ROUND 6, ITEM 4: optional header fields (institution, subject code,
# date, class/division) print only when filled in.
# -----------------------------
def test_header_prints_optional_fields_when_filled():
    paper = _mock_paper()
    paper["institution"] = "Example Institute of Technology"
    paper["subject_code"] = "CS301"
    paper["exam_date"] = "2026-03-14"
    paper["class_division"] = "III B.Tech CSE - A"
    text = _docx_text(paper_export.build_docx(paper, "student"))
    assert "Example Institute of Technology" in text
    assert "Networks (CS301)" in text
    assert "Date: 2026-03-14" in text
    assert "Class/Division: III B.Tech CSE - A" in text


def test_header_omits_optional_fields_entirely_when_not_filled():
    text = _docx_text(paper_export.build_docx(_mock_paper(), "student"))
    assert "Date:" not in text
    assert "Class/Division:" not in text
