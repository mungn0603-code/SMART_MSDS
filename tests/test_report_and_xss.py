"""Unit tests for XSS escaping, cameo_service_v7 prompt unification, export helpers, and script CLI safety."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import export_report as EX  # noqa: E402
import prompts_v7 as P7  # noqa: E402
import report_generator as RG  # noqa: E402
from compatibility_engine import (  # noqa: E402
    CompatibilityEngine,
    CompatibilityVerdict,
    GroupPairResult,
)

DB_PATH = ROOT / "data" / "reactivity_reference.db"
APP_PATH = ROOT / "app" / "streamlit_app.py"


def test_esc_escapes_html_and_quotes():
    payload = '<script>alert("xss")</script> & \'test\''
    out = RG.esc(payload)
    assert "<script>" not in out
    assert "&lt;script&gt;" in out
    assert "&quot;xss&quot;" in out
    assert "&#x27;test&#x27;" in out
    assert "&amp;" in out


def test_badge_html_sanitizes_class_and_escapes_label():
    malicious = '"><img src=x onerror=alert(1)>'
    html_out = RG.badge_html(malicious)
    assert "mv-badge--abstain" in html_out
    assert "<img" not in html_out
    assert "&lt;img" in html_out


def test_placement_html_escapes_dynamic_values():
    plan = {
        "together": [("그룹<script>", "물질A<img src=x> + 물질B")],
        "alone": [],
        "separate": [("산&염기", 'A"B ↔ C\'D')],
        "review": [],
        "limits": ["<svg onload=alert(1)>"],
    }
    out = RG.placement_html(plan)
    assert "<script>" not in out
    assert "<img" not in out
    assert "<svg" not in out
    assert "&lt;script&gt;" in out
    assert "&lt;svg onload=alert(1)&gt;" in out


def test_pair_detail_html_escapes_all_fields():
    verdict = CompatibilityVerdict(
        query_a="a",
        query_b="b",
        category="Incompatible",
        evidence_grade="Reference<script>",
        disclaimer="disc",
        reasons=["reason"],
        group_pair_details=[
            GroupPairResult(
                group_a_id=1,
                group_b_id=2,
                group_a_name="<b onmouseover=alert(1)>A</b>",
                group_b_name="B&C",
                category="Incompatible",
                description="desc",
                hazard_codes="R1,<script>",
                gas_products="H2,<img src=x>",
            )
        ],
        abstain_notes=["<script>bad</script>"],
    )
    parts = RG.pair_detail_html(verdict, '<script>A</script>', 'B"C')
    combined = (
        parts["header_html"]
        + "".join(parts["abstain_html_list"])
        + parts["kr_panel_html"]
        + parts["grade_html"]
    )
    assert "<script>" not in combined
    assert "<img" not in combined
    assert "<b onmouseover" not in combined
    assert "&lt;script&gt;" in combined


def test_streamlit_app_has_no_reverse_import_and_no_unsafe_llm_markdown():
    source = APP_PATH.read_text(encoding="utf-8")
    assert "scripts" not in "\n".join(
        line for line in source.splitlines() if "sys.path" in line or line.strip().startswith(("import ", "from "))
    ), "app/streamlit_app.py must not reverse-import scripts/"

    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "markdown":
            has_unsafe = any(
                kw.arg == "unsafe_allow_html" and isinstance(kw.value, ast.Constant) and kw.value.value is True
                for kw in node.keywords
            )
            if has_unsafe and node.args:
                arg_src = ast.get_source_segment(source, node.args[0]) or ""
                assert 'cached_report["content"]' not in arg_src
                assert 'pair_exp["content"]' not in arg_src
                assert "_badgify_markdown" not in arg_src


def test_v7_prompt_unification_pair_and_multi_substance():
    calls = []

    def fake_chat(messages, *, max_tokens, reasoning_effort):
        calls.append({"messages": messages, "max_tokens": max_tokens, "reasoning_effort": reasoning_effort})
        return {"choices": [{"message": {"content": "판정: Incompatible\n\n위험 이유: 테스트 설명\n\n[사용한 근거: 1]"}}]}

    with CompatibilityEngine(str(DB_PATH)) as eng:
        v2 = eng.judge_combination_by_cas(["7646-85-7", "7697-37-2"])
        v3 = eng.judge_combination_by_cas(["7664-93-9", "1310-73-2", "67-56-1"])

    names = {
        "7646-85-7": "염화아연",
        "7697-37-2": "질산",
        "7664-93-9": "황산",
        "1310-73-2": "수산화나트륨",
        "67-56-1": "메탄올",
    }

    r2 = RG.generate_final_report(DB_PATH, v2, names, chat_fn=fake_chat)
    assert r2["error"] is None
    assert r2["prompt_version"] == P7.PROMPT_VERSION == "cameo_service_v7"
    assert len(r2["pair_explanations"]) == 1
    assert calls[0]["messages"][0] == {"role": "system", "content": P7.SYSTEM_PROMPT}
    assert "[CAMEO 반응성 그룹 조회" in calls[0]["messages"][1]["content"]
    assert "판정: Incompatible" in r2["content"]

    calls.clear()
    r3 = RG.generate_final_report(DB_PATH, v3, names, max_v7_pairs=2, chat_fn=fake_chat)
    assert r3["error"] is None
    assert r3["prompt_version"] == "cameo_service_v7"
    assert 1 <= len(r3["pair_explanations"]) <= 2
    assert "## 1. 분리 필요 관계" in r3["content"]
    assert "## 2. 주요 조합 상세 설명 (cameo_service_v7)" in r3["content"]
    assert all(c["messages"][0]["content"] == P7.SYSTEM_PROMPT for c in calls)


def test_export_report_graceful_and_roundtrip():
    sample = "## 1. 요약\n\n| 판정 | 물질 A | 물질 B | 주요 위험 |\n|---|---|---|---|\n| 부적합 | 산<1> | 염기&2 | 발열 |\n"
    if EX.is_docx_available():
        assert len(EX.build_docx_bytes(sample)) > 1000
    if EX.is_pdf_available():
        assert len(EX.build_pdf_bytes(sample)) > 500


def test_scripts_support_help_without_side_effects():
    scripts = [
        "scripts/2_registry/build_chemical_group_membership.py",
        "scripts/2_registry/pubchem_verify_groups.py",
        "scripts/3_corpus/build_service_embedding_cache.py",
        "scripts/3_corpus/seed_reactivity_reference.py",
        "scripts/3_corpus/seed_self_reactivity.py",
        "scripts/5_generation/run_cameo_context_pilot.py",
        "scripts/6_eval/analyze_generation.py",
        "scripts/6_eval/build_pair_report.py",
    ]
    mtime_before = DB_PATH.stat().st_mtime_ns
    for rel in scripts:
        proc = subprocess.run(
            [sys.executable, str(ROOT / rel), "--help"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 0, f"{rel} --help failed: {proc.stderr}"
        assert "usage:" in proc.stdout.lower(), f"{rel} missing argparse usage"
    assert DB_PATH.stat().st_mtime_ns == mtime_before, "DB was mutated during --help!"


def test_no_archive_path_references_in_code_or_tests():
    offenders = []
    this_file = Path(__file__).resolve()
    for folder in ("src", "app", "scripts", "tests"):
        for path in sorted((ROOT / folder).rglob("*.py")):
            if path.resolve() == this_file:
                continue
            text = path.read_text(encoding="utf-8")
            if "archive/" in text or 'ROOT / "archive"' in text:
                offenders.append(str(path.relative_to(ROOT)))
    assert not offenders, f"Stale archive/ path references found in: {offenders}"
