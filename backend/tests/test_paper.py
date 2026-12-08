"""
Tests for paper.py -- pure Python, no server/database/network needed.
"""
import pytest

import bloom
import paper


# -----------------------------
# Preset totals
# -----------------------------
def test_mid_sem_50_totals():
    p = paper.PRESET_PATTERNS["mid_sem_50"]
    assert paper.validate_pattern(p) == []
    assert paper.total_marks(p) == 50
    # A: 5x2=10, B: 5x5=25 (all 5 printed), C: 2x10=20 (one option each) -> 55.
    assert paper.marks_on_paper(p) == 55


def test_end_sem_100_totals():
    p = paper.PRESET_PATTERNS["end_sem_100"]
    assert paper.validate_pattern(p) == []
    assert paper.total_marks(p) == 100
    # A: 10x2=20, B: 8x5=40 (all 8 printed), C: 5x10=50 -> 110.
    assert paper.marks_on_paper(p) == 110


def test_mcq_30_totals():
    p = paper.PRESET_PATTERNS["mcq_30"]
    assert paper.validate_pattern(p) == []
    assert paper.total_marks(p) == 30
    assert paper.marks_on_paper(p) == 30  # no choice sections -- both are equal


# -----------------------------
# validate_pattern
# -----------------------------
def test_validate_pattern_empty_sections():
    p = paper.Pattern(key="bad", name="Bad", duration_minutes=60, sections=())
    errors = paper.validate_pattern(p)
    assert any("no sections" in e for e in errors)


def test_validate_pattern_non_positive_marks():
    p = paper.Pattern(key="bad", name="Bad", duration_minutes=60, sections=(
        paper.Section(key="A", title="A", instructions="", marks_each=0, num_questions=5),
    ))
    errors = paper.validate_pattern(p)
    assert any("marks_each must be positive" in e for e in errors)


def test_validate_pattern_non_positive_num_questions():
    p = paper.Pattern(key="bad", name="Bad", duration_minutes=60, sections=(
        paper.Section(key="A", title="A", instructions="", marks_each=5, num_questions=0),
    ))
    errors = paper.validate_pattern(p)
    assert any("num_questions must be positive" in e for e in errors)


def test_validate_pattern_attempt_exceeds_num_questions():
    p = paper.Pattern(key="bad", name="Bad", duration_minutes=60, sections=(
        paper.Section(key="A", title="A", instructions="", marks_each=5, num_questions=3, choice="any_n", attempt=5),
    ))
    errors = paper.validate_pattern(p)
    assert any("exceeds num_questions" in e for e in errors)


def test_validate_pattern_any_n_without_attempt():
    p = paper.Pattern(key="bad", name="Bad", duration_minutes=60, sections=(
        paper.Section(key="A", title="A", instructions="", marks_each=5, num_questions=5, choice="any_n"),
    ))
    errors = paper.validate_pattern(p)
    assert any("positive attempt count" in e for e in errors)


def test_validate_pattern_mcq_marks_too_high():
    p = paper.Pattern(key="bad", name="Bad", duration_minutes=60, paper_kind="mcq", sections=(
        paper.Section(key="A", title="A", instructions="", marks_each=5, num_questions=3),
    ))
    errors = paper.validate_pattern(p)
    assert any("MCQ papers can't have marks_each > 2" in e for e in errors)


def test_validate_pattern_duplicate_section_keys():
    p = paper.Pattern(key="bad", name="Bad", duration_minutes=60, sections=(
        paper.Section(key="A", title="A", instructions="", marks_each=2, num_questions=5),
        paper.Section(key="A", title="A2", instructions="", marks_each=5, num_questions=3),
    ))
    errors = paper.validate_pattern(p)
    assert any("duplicate section key" in e for e in errors)


def test_validate_pattern_valid_presets_have_no_errors():
    for p in paper.PRESET_PATTERNS.values():
        assert paper.validate_pattern(p) == []


# -----------------------------
# Bloom presets
# -----------------------------
def test_bloom_presets_sum_to_100():
    for name, targets in paper.BLOOM_PRESETS.items():
        assert paper.validate_bloom_targets(targets) == [], f"{name} should be valid"
        assert abs(sum(targets.values()) - 100) < 0.01


def test_mcq_friendly_excludes_evaluate_and_create():
    assert paper.BLOOM_PRESETS["mcq_friendly"]["evaluate"] == 0
    assert paper.BLOOM_PRESETS["mcq_friendly"]["create"] == 0


def test_validate_bloom_targets_unknown_level():
    errors = paper.validate_bloom_targets({"bogus": 100})
    assert any("Unknown Bloom's level" in e for e in errors)


def test_validate_bloom_targets_negative():
    errors = paper.validate_bloom_targets({"remember": -5, "understand": 105})
    assert any("cannot be negative" in e for e in errors)


def test_validate_bloom_targets_not_summing_to_100():
    errors = paper.validate_bloom_targets({"remember": 50, "understand": 40})
    assert any("must sum to 100" in e for e in errors)


def test_validate_bloom_targets_within_half_point_tolerance_is_valid():
    assert paper.validate_bloom_targets({"remember": 50.3, "understand": 49.4}) == []  # sums to 99.7


def test_validate_bloom_targets_empty_is_invalid():
    assert paper.validate_bloom_targets({}) != []


# -----------------------------
# Level/type rules by marks
# -----------------------------
def test_levels_allowed_for_marks_bands():
    assert paper.levels_allowed_for_marks(1) == ["remember", "understand", "apply"]
    assert paper.levels_allowed_for_marks(2) == ["remember", "understand", "apply"]
    assert paper.levels_allowed_for_marks(3) == ["understand", "apply", "analyze", "evaluate"]
    assert paper.levels_allowed_for_marks(6) == ["understand", "apply", "analyze", "evaluate"]
    assert paper.levels_allowed_for_marks(7) == ["analyze", "evaluate", "create"]
    assert paper.levels_allowed_for_marks(10) == ["analyze", "evaluate", "create"]


@pytest.mark.parametrize("marks", [1, 2, 3, 5, 6, 7, 10])
def test_allowed_types_for_slot_non_empty_on_written_papers(marks):
    for level in paper.levels_allowed_for_marks(marks):
        types = paper.allowed_types_for_slot(level, marks, "written")
        assert types, f"{level} at {marks} marks should have at least one allowed type"
        # Every type returned must actually be valid for that level in bloom.py.
        assert set(types) <= set(bloom.get_level(level).question_types)


def test_allowed_types_for_slot_mcq_paper_restricts_to_mcq_only():
    for marks in (1, 2, 3, 5, 7, 10):
        for level in paper.levels_allowed_for_marks(marks):
            types = paper.allowed_types_for_slot(level, marks, "mcq")
            assert types in ([], ["mcq"])


def test_allowed_types_for_slot_evaluate_and_create_impossible_on_mcq():
    for marks in (3, 5, 7, 10):
        if "evaluate" in paper.levels_allowed_for_marks(marks):
            assert paper.allowed_types_for_slot("evaluate", marks, "mcq") == []
        if "create" in paper.levels_allowed_for_marks(marks):
            assert paper.allowed_types_for_slot("create", marks, "mcq") == []


@pytest.mark.parametrize("marks", [3, 5, 6, 7, 10])
def test_allowed_types_for_slot_excludes_mcq_and_true_false_above_2_marks(marks):
    # Phase 5B quality fix: a 3+ mark slot on a written paper needs an
    # actual written answer -- mcq/true_false only ever make sense for a
    # 1-2 mark slot. MCQ papers are unaffected (validate_pattern already
    # rejects marks_each > 2 there, so they never reach this band).
    for level in paper.levels_allowed_for_marks(marks):
        types = paper.allowed_types_for_slot(level, marks, "written")
        assert "mcq" not in types
        assert "true_false" not in types


@pytest.mark.parametrize("marks", [1, 2])
def test_allowed_types_for_slot_still_allows_mcq_and_true_false_at_low_marks(marks):
    for level in paper.levels_allowed_for_marks(marks):
        types = paper.allowed_types_for_slot(level, marks, "written")
        if "mcq" in bloom.get_level(level).question_types:
            assert "mcq" in types


# -----------------------------
# plan_paper: mid_sem_50 + balanced + 3 units
# -----------------------------
UNITS_3 = [
    {"id": "u1", "name": "Unit 1: Foundations", "weight": 3},
    {"id": "u2", "name": "Unit 2: Core", "weight": 2},
    {"id": "u3", "name": "Unit 3: Advanced", "weight": 1},
]


def test_plan_mid_sem_50_balanced_every_slot_has_level_and_types():
    pattern = paper.PRESET_PATTERNS["mid_sem_50"]
    result = paper.plan_paper(pattern, paper.BLOOM_PRESETS["balanced"], UNITS_3)
    for entry in result["plan"]:
        assert entry["bloom_level"] is not None
        assert bloom.is_valid_level(entry["bloom_level"])
        assert entry["allowed_types"], f"slot {entry} has no allowed types"
        assert entry["bloom_level"] in paper.levels_allowed_for_marks(entry["marks"])


def test_plan_mid_sem_50_balanced_all_six_levels_covered():
    # Phase 5A fix: every targeted level must get at least one slot if any
    # slot allows it, even at the cost of overshooting its target -- for
    # mid_sem_50 + balanced that means all six levels show up, including
    # Create (which can only ever land on a 10-mark either_or question).
    pattern = paper.PRESET_PATTERNS["mid_sem_50"]
    result = paper.plan_paper(pattern, paper.BLOOM_PRESETS["balanced"], UNITS_3)
    planned = result["blueprint_planned"]["by_level"]
    for level in bloom.level_keys():
        assert planned[level] > 0, f"{level} got zero marks"

    create_slots = [e for e in result["plan"] if e["bloom_level"] == "create"]
    assert create_slots
    assert all(e["marks"] == 10 for e in create_slots)
    assert result["warnings"] == []  # nothing is actually unreachable here


def test_plan_mid_sem_50_balanced_levels_close_to_target_where_possible():
    pattern = paper.PRESET_PATTERNS["mid_sem_50"]
    result = paper.plan_paper(pattern, paper.BLOOM_PRESETS["balanced"], UNITS_3)
    planned = result["blueprint_planned"]["by_level"]
    target = result["blueprint_target"]
    warned_levels = {
        level for level in bloom.level_keys()
        if any(bloom.get_level(level).label in w for w in result["warnings"])
    }
    max_slot_marks = max(s.marks_each for s in pattern.sections)
    for level in bloom.level_keys():
        if level in warned_levels:
            continue  # explicitly flagged as structurally unreachable -- exempt
        assert abs(planned[level] - target[level]) <= max_slot_marks, (
            f"{level}: planned {planned[level]} vs target {target[level]}"
        )


def test_plan_mid_sem_50_balanced_every_unit_used():
    pattern = paper.PRESET_PATTERNS["mid_sem_50"]
    result = paper.plan_paper(pattern, paper.BLOOM_PRESETS["balanced"], UNITS_3)
    by_unit = result["blueprint_planned"]["by_unit"]
    for unit in UNITS_3:
        assert by_unit[unit["id"]] > 0, f"unit {unit['id']} was never used"


def test_plan_mid_sem_50_balanced_sections_a_and_b_use_at_least_two_units():
    # Phase 5A fix: with 2+ units, no section with 2+ questions may come
    # from a single unit. Section A (5 questions) and Section B (5
    # questions) both qualify; Section C is all either_or pairs (each
    # pair now drawing a single shared unit for both options -- Fix round
    # 5, item 9) so it isn't checked here.
    pattern = paper.PRESET_PATTERNS["mid_sem_50"]
    result = paper.plan_paper(pattern, paper.BLOOM_PRESETS["balanced"], UNITS_3)
    units_by_section = {}
    for entry in result["plan"]:
        units_by_section.setdefault(entry["section"], set()).add(entry["unit_id"])

    assert len(units_by_section["A"]) >= 2
    assert len(units_by_section["B"]) >= 2


def test_plan_mid_sem_50_balanced_sections_ordered_low_to_high_level():
    # EXTRA: within each section, questions run lower Bloom level first;
    # an either_or pair (one group, two options) always stays together.
    pattern = paper.PRESET_PATTERNS["mid_sem_50"]
    result = paper.plan_paper(pattern, paper.BLOOM_PRESETS["balanced"], UNITS_3)

    by_section = {}
    for entry in result["plan"]:
        by_section.setdefault(entry["section"], []).append(entry)

    for section_entries in by_section.values():
        orders = [bloom.get_level(e["bloom_level"]).order for e in section_entries]
        assert orders == sorted(orders), f"not ascending: {orders}"

    # Section C's pairs must still be adjacent and share a level/number.
    c_entries = by_section["C"]
    assert c_entries[0]["number"] == c_entries[1]["number"]
    assert c_entries[0]["bloom_level"] == c_entries[1]["bloom_level"]
    assert c_entries[2]["number"] == c_entries[3]["number"]
    assert c_entries[2]["bloom_level"] == c_entries[3]["bloom_level"]


def test_plan_mid_sem_50_balanced_units_roughly_proportional_within_section():
    # EXTRA: within each section, each unit gets roughly its weighted
    # share of that section's *questions* -- for weights 3:2:1 over a
    # 5-question section, the standard (largest-remainder) proportional
    # split is 2/2/1, not a uniform ~1.67 each, and the heaviest unit
    # never ends up with fewer questions than the lightest.
    pattern = paper.PRESET_PATTERNS["mid_sem_50"]
    result = paper.plan_paper(pattern, paper.BLOOM_PRESETS["balanced"], UNITS_3)

    for section_key in ("A", "B"):
        question_units = []
        for entry in result["plan"]:
            if entry["section"] != section_key:
                continue
            if entry["option"] in (None, "a"):  # count each question once
                question_units.append(entry["unit_id"])

        assert len(question_units) == 5
        counts = {uid: question_units.count(uid) for uid in ("u1", "u2", "u3")}
        assert sum(counts.values()) == 5
        assert counts["u1"] >= counts["u3"]  # heaviest unit never trails the lightest
        assert all(c >= 1 for c in counts.values())  # every unit represented


def test_plan_mid_sem_50_balanced_unit_totals_equal_marks_on_paper():
    # Phase 5A fix: units are counted the same way as levels (either_or's
    # option (a) only), so by_unit sums to marks_on_paper, not more.
    pattern = paper.PRESET_PATTERNS["mid_sem_50"]
    result = paper.plan_paper(pattern, paper.BLOOM_PRESETS["balanced"], UNITS_3)
    by_unit = result["blueprint_planned"]["by_unit"]
    assert sum(by_unit.values()) == paper.marks_on_paper(pattern) == 55


def test_plan_mid_sem_50_balanced_units_including_alternatives_counts_both_options():
    pattern = paper.PRESET_PATTERNS["mid_sem_50"]
    result = paper.plan_paper(pattern, paper.BLOOM_PRESETS["balanced"], UNITS_3)
    by_unit = result["blueprint_planned"]["by_unit"]
    with_alt = result["blueprint_planned"]["units_including_alternatives"]
    # Section C contributes an extra marks_each per either_or pair (the
    # "(b)" option) once both options are counted.
    assert sum(with_alt.values()) == sum(by_unit.values()) + 20
    for uid in by_unit:
        assert with_alt[uid] >= by_unit[uid]


def test_plan_mid_sem_50_balanced_either_or_options_share_level_marks_and_unit():
    # Fix round 5, item 9: both options of an either_or pair must come
    # from the SAME unit/document -- otherwise a student could skip
    # studying a whole unit entirely just by always picking whichever
    # option matches the one they prepared.
    pattern = paper.PRESET_PATTERNS["mid_sem_50"]
    result = paper.plan_paper(pattern, paper.BLOOM_PRESETS["balanced"], UNITS_3)
    pairs = {}
    for entry in result["plan"]:
        if entry["option"] is not None:
            pairs.setdefault((entry["section"], entry["number"]), []).append(entry)

    assert len(pairs) == 2  # mid_sem_50's section C has 2 either_or questions
    for (_section, _number), options in pairs.items():
        assert len(options) == 2
        a, b = options
        assert a["bloom_level"] == b["bloom_level"]
        assert a["marks"] == b["marks"]
        assert a["unit_id"] == b["unit_id"]


def test_plan_mid_sem_50_balanced_sums_match_marks_on_paper():
    pattern = paper.PRESET_PATTERNS["mid_sem_50"]
    result = paper.plan_paper(pattern, paper.BLOOM_PRESETS["balanced"], UNITS_3)
    assert sum(result["blueprint_planned"]["by_level"].values()) == paper.marks_on_paper(pattern)


# -----------------------------
# plan_paper: mcq_30 + mcq_friendly
# -----------------------------
def test_plan_mcq_30_mcq_friendly_uses_only_mcq():
    pattern = paper.PRESET_PATTERNS["mcq_30"]
    result = paper.plan_paper(pattern, paper.BLOOM_PRESETS["mcq_friendly"], [{"id": "u1", "weight": 1}])
    for entry in result["plan"]:
        assert entry["allowed_types"] == ["mcq"]


def test_plan_mcq_30_mcq_friendly_analyze_target_is_now_reachable():
    # Fix round 6, item 6: Analyze used to be unreachable on ANY MCQ
    # paper, no matter the preset -- every mcq_30 slot is 1 mark (the
    # "low" band), and levels_allowed_for_marks() excluded Analyze from
    # that band outright, before the type check even got a say (even
    # though bloom.py's own Analyze question_types already includes
    # "mcq"). mcq_friendly's own 15% Analyze target used to warn
    # "can't be met" on literally every MCQ paper that used it. A
    # well-written single-best-answer MCQ CAN genuinely test analysis
    # (e.g. "which option best explains why X causes Y"), so
    # levels_allowed_for_marks() now allows Analyze at the low band
    # specifically for paper_kind == "mcq" -- Evaluate/Create stay
    # impossible (bloom.py's question_types for both never include
    # "mcq" at all, regardless of marks band).
    pattern = paper.PRESET_PATTERNS["mcq_30"]
    result = paper.plan_paper(pattern, paper.BLOOM_PRESETS["mcq_friendly"], [{"id": "u1", "weight": 1}])
    assert not any("can't be met" in w for w in result["warnings"])
    assert result["blueprint_planned"]["by_level"]["analyze"] > 0
    assert result["blueprint_planned"]["by_level"]["evaluate"] == 0
    assert result["blueprint_planned"]["by_level"]["create"] == 0
    assert len(result["plan"]) == 30
    assert sum(result["blueprint_planned"]["by_level"].values()) == paper.marks_on_paper(pattern)


def test_plan_mcq_30_balanced_preset_still_warns_for_evaluate_and_create():
    # The "balanced" preset is the one that should still warn (its own
    # non-zero Evaluate/Create targets are genuinely impossible on any
    # MCQ paper) -- confirms the item 6 fix is narrowly scoped to
    # Analyze, not a blanket "MCQ papers never warn" change.
    pattern = paper.PRESET_PATTERNS["mcq_30"]
    result = paper.plan_paper(pattern, paper.BLOOM_PRESETS["balanced"], [{"id": "u1", "weight": 1}])
    assert any("Evaluate" in w and "can't be met" in w for w in result["warnings"])
    assert any("Create" in w and "can't be met" in w for w in result["warnings"])
    assert not any("Analyze" in w and "can't be met" in w for w in result["warnings"])


def test_levels_allowed_for_marks_mcq_adds_analyze_at_low_band():
    assert "analyze" not in paper.levels_allowed_for_marks(2, "written")
    assert "analyze" in paper.levels_allowed_for_marks(2, "mcq")
    # Unaffected at higher bands, where analyze was already allowed.
    assert paper.levels_allowed_for_marks(5, "mcq") == paper.levels_allowed_for_marks(5, "written")
    assert paper.levels_allowed_for_marks(8, "mcq") == paper.levels_allowed_for_marks(8, "written")


# -----------------------------
# Determinism
# -----------------------------
def test_plan_paper_is_deterministic():
    pattern = paper.PRESET_PATTERNS["mid_sem_50"]
    result1 = paper.plan_paper(pattern, paper.BLOOM_PRESETS["balanced"], UNITS_3)
    result2 = paper.plan_paper(pattern, paper.BLOOM_PRESETS["balanced"], UNITS_3)
    assert result1 == result2


def test_plan_paper_deterministic_for_end_sem_higher_order():
    pattern = paper.PRESET_PATTERNS["end_sem_100"]
    units = [{"id": "u1", "weight": 1}, {"id": "u2", "weight": 1}]
    result1 = paper.plan_paper(pattern, paper.BLOOM_PRESETS["higher_order"], units)
    result2 = paper.plan_paper(pattern, paper.BLOOM_PRESETS["higher_order"], units)
    assert result1 == result2
    assert len(result1["plan"]) == 10 + 8 + 5 * 2  # A + B + C(a/b each)


def test_plan_paper_no_units_does_not_crash():
    pattern = paper.PRESET_PATTERNS["mid_sem_50"]
    result = paper.plan_paper(pattern, paper.BLOOM_PRESETS["balanced"], [])
    assert all(entry["unit_id"] is None for entry in result["plan"])
    assert result["blueprint_planned"]["by_unit"] == {}
