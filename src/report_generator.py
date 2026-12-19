"""서비스 리포트 생성 및 안전한 HTML 헬퍼 모듈.

`app/streamlit_app.py`의 비즈니스 로직(CAS 직접조회, 관리 그룹/배치 판정,
벤치마크 검증된 `cameo_service_v7` 프롬프트 기반 설명 생성, XSS 이스케이프 HTML 조립)을
Streamlit 의존성 없이 분리해 테스트 가능성과 재사용성을 확보한다.
"""

from __future__ import annotations

import html
import itertools
import logging
import re
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import cameo_group_lookup as CL
import kr_glossary as KRG
import llm as L
from prompts_v7 import (
    PROMPT_VERSION,
    QUERY_TEMPLATE,
    build_prompt,
    build_v7_messages,
)

logger = logging.getLogger(__name__)

SERVICE_CORPUS_TAG = "service"

SECTION_LABEL = {
    2: "§2 유해성·위험성",
    3: "§3 구성성분",
    9: "§9 물리화학적 특성",
    10: "§10 안정성 및 반응성",
}

CATEGORY_LABEL = {
    "Incompatible": "부적합 · Incompatible",
    "Caution": "주의 · Caution",
    "Compatible": "적합 · Compatible",
    "Abstain": "판단 보류 · Abstain",
}

_BADGE_CLASS_ALLOWLIST = {
    "Incompatible": "incompatible",
    "Caution": "caution",
    "Compatible": "compatible",
    "Abstain": "abstain",
}

BADGE_COLORS = {
    "Incompatible": ("FEF2F2", "B91C1C"),
    "Caution": ("FFFBEB", "92400E"),
    "Compatible": ("F0FDF4", "15803D"),
    "Abstain": ("F1F5F9", "475569"),
}

JUDGEMENT_BASIS = (
    "본 판정은 CAMEO 68그룹 반응성 매트릭스 대조 결과([참고자료] 등급)에 기반하며, "
    "단독으로 최종 위험성평가의 근거로 사용할 수 없다. 실제 취급·저장 판단에는 KOSHA "
    "MSDS 원문과 산업안전보건법상 요구사항, 전문가 검토를 반드시 병행해야 한다."
)

HAZARD_SHORT = {
    "C": "부식성 생성물",
    "E": "폭발성 생성물",
    "F": "인화성 생성물",
    "G": "기체 발생·압력 상승",
    "NR": "알려진 위험 반응 없음",
    "R1": "발열",
    "R2": "가열 시 불안정",
    "R3": "격렬·폭발적 반응",
    "R4": "격렬한 중합",
    "T": "독성 생성물",
    "UR": "위험 가능(근거 불충분)",
}

PLACEMENT_RULES = [
    "부적합 조합 → 분리 보관",
    "주의 조합 → 동일 구역 배치 여부 검토",
    "단독 관리가 필요한 물질 → 별도 배치",
]

PLACEMENT_LIMIT = (
    "본 결과는 CAMEO에 등록된 반응성 정보를 기준으로 산출되었습니다. "
    "CAMEO에 반영되지 않은 추가 반응 가능성은 포함하지 않으며, 새로운 데이터가 확보되면 "
    "재평가가 필요합니다."
)

_PLACEMENT_BLOCKS = (
    ("동일 구역 배치", "together"),
    ("단독 관리", "alone"),
    ("분리 배치", "separate"),
    ("배치 검토 (주의)", "review"),
)

_PAIR_SEVERITY_RANK = {"Incompatible": 0, "Caution": 1, "Abstain": 2, "Compatible": 3}


def esc(value: object) -> str:
    """HTML 특수문자를 이스케이프한다(XSS 방지)."""
    return html.escape("" if value is None else str(value), quote=True)


def category_from_ko(word: str) -> str | None:
    """판정 한글 표기(부적합/주의/적합/판단 보류) -> category 키."""
    w = re.sub(r"\s+", "", word.strip())
    return {
        "부적합": "Incompatible",
        "주의": "Caution",
        "적합": "Compatible",
        "판단보류": "Abstain",
    }.get(w)


def badge_html(category: str, compact: bool = False) -> str:
    """판정 배지 HTML. CSS 클래스는 허용 목록으로 제한하고 라벨은 이스케이프한다."""
    cls = _BADGE_CLASS_ALLOWLIST.get(category, "abstain")
    label = CATEGORY_LABEL.get(category, str(category))
    if compact:
        label = label.split(" · ")[0]
    return f'<span class="mv-badge mv-badge--{cls}"><span class="dot"></span>{esc(label)}</span>'


def msds_context(db_path: Path | str, cas_list: list[str], corpus_tag: str = SERVICE_CORPUS_TAG) -> list[dict]:
    """주어진 CAS 목록의 §2·§10 청크를 결정적 순서로 직접 조회한다(검색 미사용)."""
    order: dict[str, int] = {}
    for cas in cas_list:
        order.setdefault(cas, len(order))
    if not order:
        return []
    holes = ",".join("?" * len(order))
    with closing(sqlite3.connect(db_path)) as con:
        rows = con.execute(
            "select c.chunk_id, c.text, c.cas_number, c.section, c.chemical_name from rag_chunks c "
            "join rag_corpus_membership m on m.cas_number = c.cas_number "
            f"where m.corpus_tag = ? and c.granularity = 'section' "
            f"and c.section in (2, 10) and c.cas_number in ({holes})",
            (corpus_tag, *order),
        ).fetchall()
    rows.sort(key=lambda r: (order.get(r[2], 9), r[3], r[0]))
    return [
        {
            "chunk_id": r[0],
            "text": r[1],
            "cas_number": r[2],
            "section": r[3],
            "chemical_name": r[4],
        }
        for r in rows
    ]


def pair_context(db_path: Path | str, cas_a: str, cas_b: str, corpus_tag: str = SERVICE_CORPUS_TAG) -> list[dict]:
    """두 물질 쌍의 §2·§10 직접조회 래퍼."""
    return msds_context(db_path, [cas_a, cas_b], corpus_tag=corpus_tag)


def compatible_groups(verdict) -> list[list[str]]:
    """서로 전부 Compatible 인 물질끼리 묶는다(greedy clique cover)."""
    ok: dict[tuple[str, str], bool] = {}
    for (a, b), v in zip(itertools.combinations(verdict.inputs, 2), verdict.pair_verdicts):
        ok[(a, b)] = ok[(b, a)] = v.category == "Compatible"
    groups: list[list[str]] = []
    for cas in verdict.inputs:
        for g in groups:
            if all(ok[(cas, other)] for other in g):
                g.append(cas)
                break
        else:
            groups.append([cas])
    return groups


def major_risk_pairs(verdict, names: dict[str, str]) -> list[dict[str, str]]:
    """부적합/주의 쌍만 골라 분리 필요 관계 표 데이터를 결정론적으로 생성한다."""
    out: list[dict[str, str]] = []
    for (ca, cb), v in zip(itertools.combinations(verdict.inputs, 2), verdict.pair_verdicts):
        if v.category not in ("Incompatible", "Caution"):
            continue
        worst = [d for d in v.group_pair_details if d.category == v.category]
        d0 = worst[0] if worst else None
        codes = [c.strip() for c in ((d0.hazard_codes if d0 else None) or "").split(",") if c.strip()]
        risk = " · ".join(HAZARD_SHORT.get(c, c) for c in codes)
        if not risk:
            risk = (((d0.description if d0 and d0.description else "") or "; ".join(v.reasons))[:80] or "확인되지 않음")
        out.append(
            {
                "판정": CATEGORY_LABEL.get(v.category, v.category).split(" · ")[0],
                "물질A": names.get(ca, ca),
                "물질B": names.get(cb, cb),
                "위험": risk,
            }
        )
    rank = {"부적합": 0, "주의": 1}
    out.sort(key=lambda m: (rank.get(m["판정"], 9), -len(m["위험"])))
    return out


def _group_label(cas_list: list[str], verdict, limit: int = 3) -> str:
    """물질들이 속한 CAMEO 반응성 그룹의 한글명을 이어 붙인 라벨."""
    prof = {pr.cas: pr for pr in verdict.profiles}
    out: list[str] = []
    for cas in cas_list:
        for g in (prof[cas].groups if cas in prof else []):
            kr = KRG.kr_group(g)
            if kr not in out:
                out.append(kr)
    return " · ".join(out[:limit]) or "분류 정보 없음"


def placement_plan(verdict, contexts: list[dict], names: dict[str, str]) -> dict:
    """배치 결과 = 관리 그룹(동일 구역/단독) + 부적합 쌍(분리) + 주의 쌍(검토)."""
    groups = compatible_groups(verdict)

    def nm(c: str) -> str:
        return names.get(c, c)

    together = [(_group_label(g, verdict), " + ".join(nm(c) for c in g)) for g in groups if len(g) > 1]
    alone = [(_group_label(g, verdict), nm(g[0])) for g in groups if len(g) == 1]

    separate, review = [], []
    for (ca, cb), v in zip(itertools.combinations(verdict.inputs, 2), verdict.pair_verdicts):
        if v.category not in ("Incompatible", "Caution"):
            continue
        item = (
            f"{_group_label([ca], verdict, 2)} ↔ {_group_label([cb], verdict, 2)}",
            f"{nm(ca)} ↔ {nm(cb)}",
        )
        (separate if v.category == "Incompatible" else review).append(item)

    limits = []
    unmapped = [pr.cas for pr in verdict.profiles if not pr.mapped]
    if unmapped:
        limits.append(
            "CAMEO 반응성 그룹 매핑이 없어 판정하지 못한 물질: " + ", ".join(nm(c) for c in unmapped)
        )
    have = {c["cas_number"] for c in contexts}
    no_ev = [c for c in verdict.inputs if c not in have]
    if no_ev:
        limits.append("MSDS §2·§10 근거가 없는 물질: " + ", ".join(nm(c) for c in no_ev))
    n_abstain = sum(1 for v in verdict.pair_verdicts if v.category == "Abstain")
    if n_abstain:
        limits.append(f"근거 부족으로 판정하지 않은(판단 보류) 조합 {n_abstain}건")
    limits.append(
        "농도·온도·상(phase)·혼합비 정보가 입력에 없어 반응의 강도와 발생 "
        "가능성은 이 결과만으로 확정할 수 없습니다"
    )

    return {
        "together": together,
        "alone": alone,
        "separate": separate,
        "review": review,
        "limits": limits,
    }


def placement_markdown(plan: dict) -> str:
    """DOCX/PDF 용 배치 판정 마크다운."""
    out = ["## 3. 물질 배치 판정", "", "### 배치 원칙", ""]
    out += [f"- {r}" for r in PLACEMENT_RULES]
    out += ["", "### 배치 결과", ""]
    for title, key in _PLACEMENT_BLOCKS:
        if plan[key]:
            out.append(f"**{title}**")
            out += [f"- {label}: {members}" for label, members in plan[key]]
            out.append("")
    out += ["### 판정의 한계", "", PLACEMENT_LIMIT, ""]
    out += [f"- {x}" for x in plan["limits"]]
    return "\n".join(out)


def placement_html(plan: dict) -> str:
    """화면용 <details> 아코디언. 모든 동적 문자열을 HTML 이스케이프한다."""

    def block(title: str, items: list[tuple[str, str]]) -> str:
        rows = "".join(f"<li><b>{esc(label)}</b>: {esc(members)}</li>" for label, members in items)
        return f"<p class='mv-place-sub'>{esc(title)}</p><ul>{rows}</ul>"

    body = "".join(block(t, plan[k]) for t, k in _PLACEMENT_BLOCKS if plan[k])
    rules = "".join(f"<li>{esc(r)}</li>" for r in PLACEMENT_RULES)
    limits = "".join(f"<li>{esc(x)}</li>" for x in plan["limits"])
    return (
        "<div class='mv-placement'>"
        "<details><summary>배치 원칙</summary>"
        f"<ul>{rules}</ul></details>"
        "<details open><summary>배치 결과</summary>"
        f"{body}</details>"
        "<details><summary>판정의 한계</summary>"
        f"<p>{esc(PLACEMENT_LIMIT)}</p><ul>{limits}</ul></details>"
        "</div>"
    )


def pair_detail_html(verdict_pair, name_a: str, name_b: str) -> dict[str, object]:
    """선택한 쌍 패널용 안전 HTML 조각을 조립한다(모든 동적 값 이스케이프)."""
    header_html = badge_html(verdict_pair.category) + f'<div class="mv-pair-title">{esc(name_a)} × {esc(name_b)}</div>'
    abstain_html_list = [f'<div class="mv-abstain-note">{esc(n)}</div>' for n in verdict_pair.abstain_notes]

    kr_panel_html = ""
    if verdict_pair.group_pair_details:
        seen: set[tuple[str, str]] = set()
        blocks: list[str] = []
        for d in verdict_pair.group_pair_details:
            key = (d.group_a_name, d.group_b_name)
            if key in seen:
                continue
            seen.add(key)
            hz = KRG.kr_codes(d.hazard_codes, KRG.HAZARD_KR)
            gp = KRG.kr_codes(d.gas_products, KRG.GAS_KR)
            rows = "".join(f"<li>{esc(x)}</li>" for x in hz)
            if gp:
                rows += "<li>발생 가능 물질: " + esc(", ".join(gp)) + "</li>"
            blocks.append(
                f'<p class="mv-pair-group">{esc(KRG.kr_group(d.group_a_name))} × '
                f"{esc(KRG.kr_group(d.group_b_name))}</p>" + (f"<ul>{rows}</ul>" if rows else "")
            )
        kr_panel_html = '<div class="mv-pair-kr">' + "".join(blocks) + "</div>"

    grade_html = f'<span class="mv-grade-tag">CAMEO 반응성 그룹 매트릭스 · {esc(verdict_pair.evidence_grade)}</span>'
    return {
        "header_html": header_html,
        "abstain_html_list": abstain_html_list,
        "kr_panel_html": kr_panel_html,
        "grade_html": grade_html,
    }


def build_pair_v7_request(
    db_path: Path | str,
    cas_a: str,
    cas_b: str,
    name_a: str,
    name_b: str,
    *,
    query_term_a: str | None = None,
    query_term_b: str | None = None,
) -> dict:
    """쌍 하나에 대한 cameo_service_v7 요청 payload를 조립한다."""
    qa = query_term_a or name_a
    qb = query_term_b or name_b
    query = QUERY_TEMPLATE.format(a=qa, b=qb)
    with closing(sqlite3.connect(db_path)) as con:
        cameo = CL.lookup(con.cursor(), cas_a, cas_b)
    cameo_ctx = CL.format_context(cameo, name_a, name_b, detailed=True)
    contexts = pair_context(db_path, cas_a, cas_b)
    prompt = build_prompt(query, cameo_ctx, contexts)
    messages = build_v7_messages(query, cameo_ctx, contexts)
    return {
        "cas_a": cas_a,
        "cas_b": cas_b,
        "name_a": name_a,
        "name_b": name_b,
        "query": query,
        "cameo": cameo,
        "cameo_ctx": cameo_ctx,
        "contexts": contexts,
        "prompt": prompt,
        "messages": messages,
        "prompt_version": PROMPT_VERSION,
    }


def explain_pair_v7(
    db_path: Path | str,
    cas_a: str,
    cas_b: str,
    name_a: str,
    name_b: str,
    *,
    query_term_a: str | None = None,
    query_term_b: str | None = None,
    chat_fn: Callable | None = None,
) -> dict:
    """단일 물질쌍에 대해 벤치마크 검증된 cameo_service_v7 프롬프트로 LLM 설명을 생성한다."""
    req = build_pair_v7_request(
        db_path,
        cas_a,
        cas_b,
        name_a,
        name_b,
        query_term_a=query_term_a,
        query_term_b=query_term_b,
    )
    caller = chat_fn or L.chat
    try:
        data = caller(
            req["messages"],
            max_tokens=L.MAX_TOKENS,
            reasoning_effort=L.REASONING_EFFORT,
        )
        content = data["choices"][0]["message"]["content"].rstrip()
        err = None
    except Exception as e:  # noqa: BLE001 - UI에서 스택트레이스 대신 사유 표시
        logger.warning("LLM v7 pair explanation failed for %s x %s: %s", cas_a, cas_b, e)
        content = None
        err = f"{type(e).__name__}: {str(e)[:300]}"
    return {
        **req,
        "content": content,
        "error": err,
    }


def _select_priority_pairs(verdict, max_pairs: int = 3) -> list[tuple[str, str, object]]:
    """다물질 조합에서 v7 설명을 생성할 우선 쌍을 위험도 순으로 고른다."""
    pairs = list(itertools.combinations(verdict.inputs, 2))
    ranked = [
        (ca, cb, pv)
        for (ca, cb), pv in zip(pairs, verdict.pair_verdicts)
    ]
    ranked.sort(key=lambda item: _PAIR_SEVERITY_RANK.get(item[2].category, 9))
    if len(ranked) <= 1:
        return ranked
    # 부적합/주의 쌍이 있으면 우선 설명(최대 max_pairs), 없으면 최상위 1쌍 설명
    risky = [item for item in ranked if item[2].category in ("Incompatible", "Caution")]
    return risky[:max_pairs] if risky else ranked[:1]


def _separation_table_markdown(risk_pairs: list[dict[str, str]]) -> str:
    if not risk_pairs:
        return "분리가 필요한 조합은 없다."
    lines = ["| 판정 | 물질 A | 물질 B | 주요 위험 |", "|---|---|---|---|"]
    for m in risk_pairs:
        vals = [m[c].replace("|", "/") for c in ("판정", "물질A", "물질B", "위험")]
        lines.append("| " + " | ".join(vals) + " |")
    return "\n".join(lines)


def generate_final_report(
    db_path: Path | str,
    verdict,
    names: dict[str, str],
    *,
    query_term_fn: Callable[[str, str], str] | None = None,
    max_v7_pairs: int = 3,
    chat_fn: Callable | None = None,
) -> dict:
    """벤치마크 검증된 cameo_service_v7 경로로 최종 보고서를 생성한다.

    - 2종(단일 쌍): 해당 쌍에 대해 cameo_service_v7(system+user) 1회 호출.
    - 3종 이상: 결정론적 분리 필요 관계 표 + 위험도 최우선 쌍(최대 max_v7_pairs건)에 대해
      각각 cameo_service_v7(system+user) 설명을 생성해 종합 보고서로 결합한다.
    """
    contexts = msds_context(db_path, list(verdict.inputs))
    plan = placement_plan(verdict, contexts, names)
    risk_pairs = major_risk_pairs(verdict, names)
    target_pairs = _select_priority_pairs(verdict, max_pairs=max_v7_pairs)

    pair_explanations: list[dict] = []
    total_prompt_chars = 0
    errors: list[str] = []

    for ca, cb, pv in target_pairs:
        na, nb = names.get(ca, ca), names.get(cb, cb)
        qa = query_term_fn(ca, na) if query_term_fn else na
        qb = query_term_fn(cb, nb) if query_term_fn else nb
        res = explain_pair_v7(
            db_path,
            ca,
            cb,
            na,
            nb,
            query_term_a=qa,
            query_term_b=qb,
            chat_fn=chat_fn,
        )
        res["verdict_category"] = pv.category
        pair_explanations.append(res)
        total_prompt_chars += len(res["prompt"])
        if res["error"]:
            errors.append(f"{na} × {nb}: {res['error']}")

    if errors and len(errors) == len(pair_explanations):
        return {
            "content": None,
            "error": "; ".join(errors),
            "contexts": contexts,
            "plan": plan,
            "risk_pairs": risk_pairs,
            "pair_explanations": pair_explanations,
            "prompt_version": PROMPT_VERSION,
            "prompt_chars": total_prompt_chars,
        }

    sections: list[str] = []
    if len(verdict.inputs) == 2 and pair_explanations:
        exp = pair_explanations[0]
        sections.append("## 1. 조합 안전성 분석 (cameo_service_v7)")
        sections.append("")
        sections.append(exp["content"] or "")
    else:
        sections.append("## 1. 분리 필요 관계")
        sections.append("")
        sections.append(_separation_table_markdown(risk_pairs))
        sections.append("")
        sections.append("## 2. 주요 조합 상세 설명 (cameo_service_v7)")
        sections.append("")
        for exp in pair_explanations:
            cat_ko = CATEGORY_LABEL.get(exp["verdict_category"], exp["verdict_category"]).split(" · ")[0]
            sections.append(f"### {exp['name_a']} × {exp['name_b']} ({cat_ko})")
            sections.append("")
            if exp["content"]:
                sections.append(exp["content"])
            else:
                sections.append(f"설명 생성 실패: {exp['error']}")
            sections.append("")

    return {
        "content": "\n".join(sections).strip(),
        "error": None,
        "contexts": contexts,
        "plan": plan,
        "risk_pairs": risk_pairs,
        "pair_explanations": pair_explanations,
        "prompt_version": PROMPT_VERSION,
        "prompt_chars": total_prompt_chars,
    }
