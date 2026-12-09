"""
Tests for the Gemini-quiz validation step in main.py --
_validate_quiz_questions(). Pure validation logic, no network calls
(real or mocked) needed. The full generate-retry-then-fallback-then-check
flow is covered separately in test_api.py, since that needs the live route.
"""
import pytest

import bloom
import main

ALL_LEVELS = bloom.level_keys()


def _mcq(**overrides):
    q = {
        "id": 1, "type": "mcq", "bloom_level": "remember",
        "question": "What is the capital of France?",
        "options": ["Paris", "London", "Berlin", "Madrid"],
        "correctAnswer": "A",
        "explanation": "Paris is the capital of France.",
        "source_index": 1
    }
    q.update(overrides)
    return q


def _true_false(**overrides):
    q = {
        "id": 2, "type": "true_false", "bloom_level": "remember",
        "question": "True or False: Paris is the capital of France.",
        "options": ["True", "False"],
        "correctAnswer": "A",
        "explanation": "True -- Paris is the capital.",
        "source_index": 1
    }
    q.update(overrides)
    return q


def _short_answer(**overrides):
    q = {
        "id": 3, "type": "short_answer", "bloom_level": "understand",
        "question": "What process do plants use to make food?",
        "correctAnswer": "Photosynthesis",
        "explanation": "Plants use photosynthesis to make food.",
        "source_index": 1
    }
    q.update(overrides)
    return q


def test_valid_questions_pass_through():
    result = main._validate_quiz_questions([_mcq(), _true_false(), _short_answer()], 1, ALL_LEVELS)
    assert len(result) == 3
    assert result[0]["options"] == ["Paris", "London", "Berlin", "Madrid"]
    assert result[1]["options"] == ["True", "False"]
    assert "options" not in result[2]
    assert result[0]["bloom_level"] == "remember"
    assert result[0]["source_index"] == 1


def test_mcq_option_letter_prefixes_are_stripped():
    # Gemini sometimes prefixes its own option text with a letter even
    # though it also returns a separate lettered correctAnswer -- that
    # must not survive into the cleaned options (it would otherwise render
    # double-lettered, e.g. "A. A) ...").
    q = _mcq(options=["A) Paris", "B) London", "C) Berlin", "D) Madrid"])
    result = main._validate_quiz_questions([q], 1, ALL_LEVELS)
    assert len(result) == 1
    assert result[0]["options"] == ["Paris", "London", "Berlin", "Madrid"]


def test_mcq_with_wrong_option_count_is_dropped():
    bad = _mcq(options=["Paris", "London", "Berlin"])  # only 3
    result = main._validate_quiz_questions([bad, _short_answer()], 1, ALL_LEVELS)
    assert len(result) == 1
    assert result[0]["type"] == "short_answer"


def test_mcq_with_duplicate_options_is_dropped():
    bad = _mcq(options=["Paris", "Paris", "Berlin", "Madrid"])
    assert main._validate_quiz_questions([bad], 1, ALL_LEVELS) == []


def test_mcq_with_invalid_correct_answer_letter_is_dropped():
    bad = _mcq(correctAnswer="E")
    assert main._validate_quiz_questions([bad], 1, ALL_LEVELS) == []


def test_true_false_with_wrong_options_is_dropped():
    bad = _true_false(options=["Yes", "No"])
    assert main._validate_quiz_questions([bad], 1, ALL_LEVELS) == []


def test_true_false_with_invalid_correct_answer_is_dropped():
    bad = _true_false(correctAnswer="C")
    assert main._validate_quiz_questions([bad], 1, ALL_LEVELS) == []


def test_question_that_leaks_its_own_answer_is_dropped():
    leaky = _short_answer(
        question="What process, called Photosynthesis, do plants use to make their own food?"
    )
    assert main._validate_quiz_questions([leaky], 1, ALL_LEVELS) == []


def test_answer_leak_check_does_not_apply_to_mcq_or_true_false():
    # mcq/true_false correctAnswer is just a letter ("A"/"B"), which
    # legitimately appears inside ordinary English question text -- the
    # leak check must only apply to types with real answer text.
    mcq_q = _mcq(question="A country in Europe has this as its capital city.")
    tf_q = _true_false(question="True or False: a European capital is being described.")
    result = main._validate_quiz_questions([mcq_q, tf_q], 1, ALL_LEVELS)
    assert len(result) == 2


def test_invalid_source_index_is_dropped():
    bad = _short_answer(source_index=5)  # only 1 source available
    assert main._validate_quiz_questions([bad], 1, ALL_LEVELS) == []


def test_missing_source_index_is_dropped():
    q = _short_answer()
    del q["source_index"]
    assert main._validate_quiz_questions([q], 1, ALL_LEVELS) == []


def test_duplicate_questions_are_dropped():
    q1 = _short_answer()
    q2 = _short_answer(id=4, explanation="A different explanation for the same question text.")
    result = main._validate_quiz_questions([q1, q2], 1, ALL_LEVELS)
    assert len(result) == 1


def test_unknown_question_type_is_dropped():
    bad = _short_answer(type="essay")
    assert main._validate_quiz_questions([bad], 1, ALL_LEVELS) == []


def test_non_dict_entries_are_dropped():
    result = main._validate_quiz_questions(["not a dict", None, _short_answer()], 1, ALL_LEVELS)
    assert len(result) == 1


def test_non_list_input_returns_empty():
    assert main._validate_quiz_questions(None, 1, ALL_LEVELS) == []
    assert main._validate_quiz_questions("nope", 1, ALL_LEVELS) == []


def test_ids_are_reassigned_sequentially_after_dropping_invalid_ones():
    bad = _mcq(options=["Paris", "London", "Berlin"])  # dropped
    good = _short_answer(id=99)
    result = main._validate_quiz_questions([bad, good], 1, ALL_LEVELS)
    assert len(result) == 1
    assert result[0]["id"] == 1


# -----------------------------
# Phase 4B: bloom_level / requested_levels checks
# -----------------------------
def test_missing_bloom_level_is_dropped():
    q = _short_answer()
    del q["bloom_level"]
    assert main._validate_quiz_questions([q], 1, ALL_LEVELS) == []


def test_invalid_bloom_level_is_dropped():
    bad = _short_answer(bloom_level="bogus")
    assert main._validate_quiz_questions([bad], 1, ALL_LEVELS) == []


def test_bloom_level_outside_requested_levels_is_dropped():
    # "understand" is valid in general, but wasn't one of the levels the
    # caller actually asked for in this quiz.
    q = _short_answer(bloom_level="understand")
    assert main._validate_quiz_questions([q], 1, ["apply", "analyze"]) == []


def test_bloom_level_within_requested_levels_passes():
    q = _short_answer(bloom_level="apply")
    result = main._validate_quiz_questions([q], 1, ["apply", "analyze"])
    assert len(result) == 1
    assert result[0]["bloom_level"] == "apply"


def test_type_not_allowed_for_its_bloom_level_is_dropped():
    # "mcq" is not one of remember/understand/apply's allowed types at the
    # "create" level (long_answer, scenario, interview only).
    bad = _mcq(bloom_level="create")
    assert main._validate_quiz_questions([bad], 1, ALL_LEVELS) == []


def test_type_allowed_for_its_bloom_level_passes():
    q = _short_answer(bloom_level="apply")  # short_answer is allowed at apply
    result = main._validate_quiz_questions([q], 1, ALL_LEVELS)
    assert len(result) == 1


# -----------------------------
# Phase 4 fixes: checker-prompt rule for directly-stated answers
# -----------------------------
def test_classifier_prompt_contains_direct_answer_rule(monkeypatch):
    import llm as llm_module

    captured = {}

    def fake_generate_json(prompt, schema, system=None):
        captured["prompt"] = prompt
        return {"items": [{"id": 1, "level": "remember"}]}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    class FakePage:
        content = "Some source text."

    main._classify_questions_with_gemini(["Some question?"], top_pages=[(1.0, FakePage())])

    assert "stated directly" in captured["prompt"]
    assert "at most Understand" in captured["prompt"]


# -----------------------------
# Phase 5B: marks_by_level / marking_scheme checks
# -----------------------------
def _paper_short_answer(**overrides):
    q = {
        "id": 1, "type": "short_answer", "bloom_level": "understand",
        "question": "Explain how condensation forms clouds.",
        "correctAnswer": "Water vapor cools and condenses into droplets.",
        "explanation": "Covered in source 1.", "source_index": 1,
        "marks": 5,
        "marking_scheme": [
            {"point": "Mentions cooling", "marks": 2},
            {"point": "Mentions droplets", "marks": 3},
        ],
    }
    q.update(overrides)
    return q


def test_paper_question_with_correct_marking_scheme_passes():
    q = _paper_short_answer()
    result = main._validate_quiz_questions(
        [q], 1, ["understand"], marks_by_level={"understand": 5}
    )
    assert len(result) == 1
    assert result[0]["marks"] == 5
    assert result[0]["marking_scheme"] == [
        {"point": "Mentions cooling", "marks": 2},
        {"point": "Mentions droplets", "marks": 3},
    ]


def test_paper_question_with_wrong_marks_value_is_dropped():
    bad = _paper_short_answer(marks=4)  # doesn't match the slot's 5
    assert main._validate_quiz_questions([bad], 1, ["understand"], marks_by_level={"understand": 5}) == []


def test_paper_marking_scheme_not_summing_to_marks_is_dropped():
    bad = _paper_short_answer(marking_scheme=[{"point": "Only partial", "marks": 2}])  # sums to 2, not 5
    assert main._validate_quiz_questions([bad], 1, ["understand"], marks_by_level={"understand": 5}) == []


def test_paper_missing_marking_scheme_is_dropped():
    bad = _paper_short_answer()
    del bad["marking_scheme"]
    assert main._validate_quiz_questions([bad], 1, ["understand"], marks_by_level={"understand": 5}) == []


def test_paper_marking_scheme_point_without_integer_marks_is_dropped():
    bad = _paper_short_answer(marking_scheme=[{"point": "Vague", "marks": "two"}])
    assert main._validate_quiz_questions([bad], 1, ["understand"], marks_by_level={"understand": 5}) == []


def test_paper_type_not_allowed_for_marks_band_is_dropped():
    # long_answer doesn't fit a 1-2 mark ("low" band) slot even though
    # "understand" generally allows it at other marks levels.
    bad = _paper_short_answer(type="long_answer", marks=2, marking_scheme=[{"point": "x", "marks": 2}])
    assert main._validate_quiz_questions([bad], 1, ["understand"], marks_by_level={"understand": 2}) == []


def test_paper_mcq_on_mcq_paper_passes_with_single_full_mark_point():
    q = _paper_short_answer(
        type="mcq", bloom_level="remember", options=["A", "B", "C", "D"], correctAnswer="A",
        marks=1, marking_scheme=[{"point": "Correct option", "marks": 1}],
    )
    result = main._validate_quiz_questions(
        [q], 1, ["remember"], marks_by_level={"remember": 1}, paper_kind="mcq"
    )
    assert len(result) == 1


def test_paper_non_marks_aware_call_is_unaffected():
    # marks_by_level omitted entirely -- behaves exactly like Phase 4B.
    q = _short_answer()
    result = main._validate_quiz_questions([q], 1, ALL_LEVELS)
    assert len(result) == 1
    assert "marks" not in result[0]


def test_classifier_prompt_omits_rule_without_sources(monkeypatch):
    import llm as llm_module

    captured = {}

    def fake_generate_json(prompt, schema, system=None):
        captured["prompt"] = prompt
        return {"items": [{"id": 1, "level": "remember"}]}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    main._classify_questions_with_gemini(["Some question?"])

    assert "stated directly" not in captured["prompt"]


# -----------------------------
# Phase 5B quality fix: grounding check (_is_grounded / _filter_grounded)
# -----------------------------
class _FakeWindow:
    def __init__(self, content):
        self.content = content


def test_is_grounded_true_when_question_shares_source_terms():
    window = _FakeWindow(
        "Cyclic Redundancy Check CRC detects transmission errors using polynomial division."
    )
    q = {
        "question": "What does CRC use to detect transmission errors?",
        "correctAnswer": "Polynomial division."
    }
    assert main._is_grounded(q, window) is True


def test_is_grounded_false_for_a_completely_different_topic():
    # Reproduces the real bug: a slot grounded in CRC/Hamming source text
    # must not pass a question that's actually about encryption key types.
    window = _FakeWindow(
        "Cyclic Redundancy Check CRC detects transmission errors using polynomial division."
    )
    q = {
        "question": "Compare symmetric and asymmetric encryption key distribution.",
        "correctAnswer": "Asymmetric keys can be published openly."
    }
    assert main._is_grounded(q, window) is False


def test_is_grounded_requires_at_least_the_minimum_shared_terms():
    window = _FakeWindow("Hamming code parity bits correct single bit transmission errors.")
    # Shares only "errors" (1 term) -- below GROUNDING_MIN_SHARED_TERMS.
    one_term_q = {"question": "Describe common network errors in a cable.", "correctAnswer": "Noise."}
    assert main._is_grounded(one_term_q, window) is False
    # Shares "parity" and "bits" (2 terms) -- meets the minimum.
    two_term_q = {"question": "How do parity bits help detect errors?", "correctAnswer": "They flag mismatches."}
    assert main._is_grounded(two_term_q, window) is True


def test_filter_grounded_drops_ungrounded_question_and_logs_reason():
    window_a = _FakeWindow("Cyclic Redundancy Check CRC detects transmission errors using polynomial division.")
    window_b = _FakeWindow("Hamming code parity bits correct single bit errors in transmitted data.")
    slot_windows = [(object(), window_a), (object(), window_b)]

    grounded_q = {
        "question": "Explain CRC polynomial division for error detection.",
        "correctAnswer": "It uses the division remainder.", "source_index": 1
    }
    ungrounded_q = {
        "question": "Compare symmetric and asymmetric encryption approaches.",
        "correctAnswer": "Asymmetric keys are public.", "source_index": 2
    }

    drop_log = []
    result = main._filter_grounded([grounded_q, ungrounded_q], slot_windows, drop_log)

    assert result == [grounded_q]
    assert drop_log == ["not grounded in the slot's document"]


def test_filter_grounded_keeps_everything_when_all_grounded():
    window = _FakeWindow("Cyclic Redundancy Check CRC detects transmission errors using polynomial division.")
    slot_windows = [(object(), window)]
    q = {
        "question": "What does CRC detect using polynomial division?",
        "correctAnswer": "Transmission errors.", "source_index": 1
    }
    assert main._filter_grounded([q], slot_windows) == [q]


# -----------------------------
# Fix round 7b, item 1: the AI-call counter used for the quiz timing log
# -----------------------------
def test_ai_call_counter_starts_at_zero_after_reset():
    main._reset_ai_call_counter()
    assert main._ai_call_count() == 0


def test_counted_generate_json_increments_on_success(monkeypatch):
    import llm as llm_module

    monkeypatch.setattr(llm_module, "generate_json", lambda prompt, schema, system=None: {"ok": True})

    main._reset_ai_call_counter()
    main._counted_generate_json("a prompt", schema={})
    main._counted_generate_json("another prompt", schema={})

    assert main._ai_call_count() == 2


def test_counted_generate_json_increments_even_when_the_call_fails(monkeypatch):
    import llm as llm_module

    def fake_generate_json(prompt, schema, system=None):
        raise llm_module.LLMUnavailableError("busy")

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    main._reset_ai_call_counter()
    with pytest.raises(llm_module.LLMUnavailableError):
        main._counted_generate_json("a prompt", schema={})

    assert main._ai_call_count() == 1


# -----------------------------
# Fix round 7b, item 2: _top_up_missing_levels(skip_check=True) -- the
# plain Quiz Builder's top-up no longer runs its own separate check-
# regenerate-recheck cascade on just the topped-up slots.
# -----------------------------
def test_top_up_skip_check_does_not_call_the_classifier(monkeypatch):
    import llm as llm_module

    existing = [_short_answer(id=1, bloom_level="remember")]
    topped_up_question = _short_answer(id=2, bloom_level="understand")
    classifier_calls = {"n": 0}

    def fake_generate_json(prompt, schema, system=None):
        if schema is main.CLASSIFIER_SCHEMA:
            classifier_calls["n"] += 1
            return {"items": [{"id": 1, "level": "understand"}]}
        return {"questions": [topped_up_question]}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    class FakePage:
        content = "Some source text."

    top_pages = [(1.0, FakePage())]
    combined, warnings = main._top_up_missing_levels(
        existing, "topic", top_pages, {"remember": 1, "understand": 1}, skip_check=True
    )

    assert classifier_calls["n"] == 0  # never checked -- skip_check=True
    assert warnings == []
    assert len(combined) == 2
    topped_up = combined[1]
    assert topped_up["bloom_check"] == "unchecked"
    assert topped_up["detected_level"] is None
    assert topped_up["reused_example"] is False


def test_top_up_without_skip_check_still_checks_as_before(monkeypatch):
    # Default behaviour (paper generation's call sites) is unchanged.
    import llm as llm_module

    existing = [_short_answer(id=1, bloom_level="remember")]
    topped_up_question = _short_answer(id=2, bloom_level="understand")
    classifier_calls = {"n": 0}

    def fake_generate_json(prompt, schema, system=None):
        if schema is main.CLASSIFIER_SCHEMA:
            classifier_calls["n"] += 1
            return {"items": [{"id": 1, "level": "understand"}]}
        return {"questions": [topped_up_question]}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    class FakePage:
        content = "Some source text."

    top_pages = [(1.0, FakePage())]
    combined, _ = main._top_up_missing_levels(
        existing, "topic", top_pages, {"remember": 1, "understand": 1}
    )

    assert classifier_calls["n"] == 1
    assert combined[1]["bloom_check"] == "verified"
