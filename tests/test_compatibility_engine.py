"""Unit tests for src/compatibility_engine.py."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from compatibility_engine import DISCLAIMER, CompatibilityEngine  # noqa: E402

DB_PATH = ROOT / "data" / "reactivity_reference.db"


def test_context_manager_and_group_pair_symmetry():
    with CompatibilityEngine(str(DB_PATH)) as eng:
        ab = eng.judge_group_pair(50, 57)
        ba = eng.judge_group_pair(57, 50)
        assert ab.category == ba.category
        assert ab.group_a_id == ba.group_a_id == 50
        assert ab.group_b_id == ba.group_b_id == 57


def test_self_reactivity_diagonal_and_unknown_group():
    with CompatibilityEngine(str(DB_PATH)) as eng:
        # Group 68 (Water and Aqueous Solutions) self-reactivity is Compatible
        water = eng.judge_group_pair(68, 68)
        assert water.category == "Compatible"
        # Group 36 (Insufficient Information for Classification) stays Unknown
        unknown_group = eng.judge_group_pair(36, 36)
        assert unknown_group.category == "Unknown"


def test_judge_pair_by_cas_incompatible_and_compatible():
    with CompatibilityEngine(str(DB_PATH)) as eng:
        # Sulfuric acid (7664-93-9) x Sodium hydroxide (1310-73-2) -> Incompatible
        v_bad = eng.judge_pair_by_cas("7664-93-9", "1310-73-2")
        assert v_bad.category == "Incompatible"
        assert v_bad.evidence_grade == "Reference"
        assert v_bad.disclaimer == DISCLAIMER
        assert v_bad.group_pair_details

        # Potassium chloride (7447-40-7) x Aluminum phosphate (7784-30-7) -> Compatible
        v_ok = eng.judge_pair_by_cas("7447-40-7", "7784-30-7")
        assert v_ok.category == "Compatible"
        assert v_ok.disclaimer == DISCLAIMER


def test_judge_pair_by_cas_unmapped_abstains():
    with CompatibilityEngine(str(DB_PATH)) as eng:
        v = eng.judge_pair_by_cas("7664-93-9", "0000-00-0")
        assert v.category == "Abstain"
        assert v.evidence_grade == "Reference"
        assert v.disclaimer == DISCLAIMER
        assert any("0000-00-0" in note for note in v.abstain_notes)


def test_judge_combination_dedup_validation_and_precedence():
    with CompatibilityEngine(str(DB_PATH)) as eng:
        with pytest.raises(ValueError):
            eng.judge_combination_by_cas(["7664-93-9", "7664-93-9"])

        # Duplicate CAS is deduplicated cleanly
        cv = eng.judge_combination_by_cas(["7664-93-9", "67-64-1", "67-64-1"])
        assert cv.inputs == ["67-64-1", "7664-93-9"]
        assert len(cv.pair_verdicts) == 1
        assert cv.category == "Incompatible"

        # Incompatible takes precedence over Abstain, while abstain_notes are preserved
        cv3 = eng.judge_combination_by_cas(["7664-93-9", "67-64-1", "0000-00-0"])
        assert len(cv3.pair_verdicts) == 3
        assert cv3.category == "Incompatible"
        assert cv3.abstain_notes
        assert any(not p.mapped for p in cv3.profiles)
        assert "| 7664-93-9 |" in cv3.to_table()
        assert len(cv3.pair_reports()) == 3
        assert DISCLAIMER in cv3.full_report()
