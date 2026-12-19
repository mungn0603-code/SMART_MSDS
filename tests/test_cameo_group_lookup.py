"""Unit tests for src/cameo_group_lookup.py."""

from __future__ import annotations

import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import cameo_group_lookup as CL  # noqa: E402

DB_PATH = ROOT / "data" / "reactivity_reference.db"


def test_lookup_reference_cases():
    with closing(sqlite3.connect(DB_PATH)) as con:
        cur = con.cursor()
        for _, cas_a, _, cas_b, expected in CL.CASES:
            res = CL.lookup(cur, cas_a, cas_b)
            assert res.category == expected, (cas_a, cas_b, res.category, expected)
            assert res.groups_a and res.groups_b
            assert res.reasons


def test_lookup_unmapped_returns_none_category():
    with closing(sqlite3.connect(DB_PATH)) as con:
        cur = con.cursor()
        res = CL.lookup(cur, "7664-93-9", "0000-00-0")
        assert res.category is None
        assert res.reasons == []
        ctx = CL.format_context(res, "황산", "미등록물질", detailed=True)
        assert "조회 불가" in ctx


def test_format_context_detailed_vs_summary():
    with closing(sqlite3.connect(DB_PATH)) as con:
        cur = con.cursor()
        res = CL.lookup(cur, "10361-37-2", "12030-88-5")
    summary = CL.format_context(res, "염화바륨", "초산화칼륨", detailed=False)
    detailed = CL.format_context(res, "염화바륨", "초산화칼륨", detailed=True)

    assert "CAMEO 판정: Incompatible" in summary
    assert "CAMEO 사유:" in summary
    assert "CAMEO 판정: Incompatible" in detailed
    assert "CAMEO 위험 정보 원문" in detailed


def test_pair_category_same_group_uses_self_reactivity():
    with closing(sqlite3.connect(DB_PATH)) as con:
        cur = con.cursor()
        r = CL.pair_category(cur, 68, "Water and Aqueous Solutions", 68, "Water and Aqueous Solutions")
    assert r.category == "Compatible"
    assert r.group_a == r.group_b == "Water and Aqueous Solutions"
