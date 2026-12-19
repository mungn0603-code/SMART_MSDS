"""서비스 UI: 물질 선택 -> CAMEO 판정 확정 -> MSDS 근거 직접조회(§2/§10) -> LLM 설명.

파이프라인 구성은 벤치마크 검증된 `cameo_service_v7` 경로(`src/prompts_v7.py`,
`src/report_generator.py`)와 동일하게 맞춘다:
  - 판정: CAMEO 68그룹 매트릭스 결정론적 조회 (`src/compatibility_engine.py`, `src/cameo_group_lookup.py`)
  - 근거 수집: `corpus_tag='service'`의 §2·§10을 CAS로 직접 조회 (`msds_context`/`pair_context`)
  - 설명 생성: `cameo_service_v7` system+user 프롬프트 + Upstage `solar-pro3` (`src/llm.py`)
  - 내보내기: DOCX/PDF (`src/export_report.py`, 선택 의존성 미설치 시 graceful fallback)

  streamlit run app/streamlit_app.py
  python app/streamlit_app.py --check   # LLM 없이 CAMEO + CAS 직접조회 + export 자체점검
"""

from __future__ import annotations

import itertools
import logging
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import numpy as np
import pandas as pd
import streamlit as st

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import export_report as EX  # noqa: E402
import llm as L  # noqa: E402
import report_generator as RG  # noqa: E402
import retrieval as R  # noqa: E402
from compatibility_engine import DISCLAIMER, CompatibilityEngine  # noqa: E402
from prompts_v7 import PROMPT_VERSION  # noqa: E402

logger = logging.getLogger(__name__)

DB_PATH = ROOT / "data" / "reactivity_reference.db"

# Windows 환경에서 로컬 루트 CA 번들이 존재할 때만 선택 적용(Linux/macOS에서는 no-op)
L._ensure_ca_bundle()

# 자유 텍스트 질의용(비활성 확장 경로) 검색 상수
MODEL, GRAN = "bge-m3-ko", "section"
SECTIONS = {2, 10}
CAND_K, TOPK = 20, 10

SERVICE_CORPUS_TAG = RG.SERVICE_CORPUS_TAG
CORPUS_TAGS = (SERVICE_CORPUS_TAG,)
BM25_TAG = "section_s210_" + SERVICE_CORPUS_TAG

SECTION_LABEL = RG.SECTION_LABEL
CATEGORY_LABEL = RG.CATEGORY_LABEL
JUDGEMENT_BASIS = RG.JUDGEMENT_BASIS

CELL_STYLE = {
    "Incompatible": "background-color:#FEF2F2;color:#B91C1C;font-weight:600;",
    "Caution": "background-color:#FFFBEB;color:#92400E;font-weight:600;",
    "Compatible": "background-color:#F0FDF4;color:#15803D;font-weight:600;",
    "Abstain": "background-color:#F8FAFC;color:#64748B;font-weight:600;",
    "—": "color:#D1D5DB;",
}

SEVERITY_DOT = {"Incompatible": "🔴", "Caution": "🟡", "Compatible": "🟢", "Abstain": "⚪"}

# 팔레트/폰트: B2B EHS 대시보드 톤(중립 배경 + 단일 accent + 배지형 판정 + 히트맵 매트릭스)
CSS = """
<style>
@import url('https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/variable/pretendardvariable-dynamic-subset.css');
@import url('https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;600&display=swap');

:root {
  --mv-bg: #F8FAFC;
  --mv-surface: #FFFFFF;
  --mv-border: #E2E8F0;
  --mv-text: #0F172A;
  --mv-text-muted: #64748B;
  --mv-text-faint: #94A3B8;
  --mv-accent: #2563EB;
  --mv-accent-weak: #EFF4FF;
  --mv-shadow: 0 1px 2px rgba(15, 23, 42, .04), 0 1px 1px rgba(15, 23, 42, .03);
  --mv-shadow-md: 0 4px 12px rgba(15, 23, 42, .06), 0 1px 2px rgba(15, 23, 42, .04);
}

html, body, .stApp, button, input, select, textarea,
.stMarkdown, .stText, [data-testid="stMetricValue"], [data-testid="stWidgetLabel"] {
  font-family: "Pretendard Variable", Pretendard, -apple-system, BlinkMacSystemFont,
               "Segoe UI", Roboto, Helvetica, Arial, sans-serif !important;
}

.stApp { background: var(--mv-bg); }
.block-container { padding-top: 1.6rem; padding-bottom: 3rem; padding-left: 1.5rem; padding-right: 1.5rem; max-width: 1480px; }
#MainMenu { visibility: hidden; }
footer { visibility: hidden; }
header[data-testid="stHeader"] { background: transparent; }

.mv-header { display: flex; align-items: center; gap: .8rem; margin-bottom: .1rem; }
.mv-logo {
  width: 38px; height: 38px; border-radius: 9px; flex-shrink: 0;
  background: var(--mv-text);
  display: flex; align-items: center; justify-content: center;
  color: #fff; font-weight: 700; font-size: .78rem; letter-spacing: .01em;
}
.mv-title { font-size: 1.4rem; font-weight: 700; color: var(--mv-text); margin: 0; line-height: 1.3; letter-spacing: -.01em; }
.mv-subtitle { color: var(--mv-text-muted); font-size: .84rem; margin-top: .1rem; }

hr.mv-divider { border: none; border-top: 1px solid var(--mv-border); margin: 1.3rem 0; }

div[data-testid="stVerticalBlockBorderWrapper"] {
  border-radius: 12px !important;
  border-color: var(--mv-border) !important;
  box-shadow: var(--mv-shadow) !important;
  background: var(--mv-surface) !important;
}

.mv-badge {
  display: inline-flex; align-items: center; gap: .45rem;
  padding: .3rem .75rem; border-radius: 6px;
  font-size: .82rem; font-weight: 600; letter-spacing: .01em;
}
.mv-badge .dot { width: 6px; height: 6px; border-radius: 50%; }
.mv-badge--incompatible { background: #FEF2F2; color: #B91C1C; }
.mv-badge--incompatible .dot { background: #DC2626; }
.mv-badge--caution { background: #FFFBEB; color: #92400E; }
.mv-badge--caution .dot { background: #D97706; }
.mv-badge--compatible { background: #F0FDF4; color: #15803D; }
.mv-badge--compatible .dot { background: #16A34A; }
.mv-badge--abstain { background: #F1F5F9; color: #475569; }
.mv-badge--abstain .dot { background: #64748B; }

.mv-grade-tag {
  font-family: "JetBrains Mono", SFMono-Regular, Consolas, monospace !important;
  font-size: .72rem; color: var(--mv-text-muted); background: var(--mv-bg);
  padding: .15rem .5rem; border-radius: 5px; border: 1px solid var(--mv-border);
}

.mv-abstain-note {
  font-size: .82rem; color: #92400E; background: #FFFBEB; border: 1px solid #FDE68A;
  border-left: 3px solid #D97706;
  border-radius: 6px; padding: .5rem .8rem; margin-bottom: .4rem;
}
.mv-disclaimer {
  border: 1px solid var(--mv-border); background: var(--mv-surface); color: var(--mv-text-muted);
  border-left: 3px solid var(--mv-text-faint);
  border-radius: 8px; padding: .85rem 1rem; font-size: .8rem; line-height: 1.6;
}
.mv-section-label {
  font-weight: 700; font-size: .82rem; color: var(--mv-text); margin: 1.6rem 0 .6rem 0;
  text-transform: uppercase; letter-spacing: .04em;
}

.mv-placement details {
  border: 1px solid var(--mv-border); border-radius: 8px; background: var(--mv-surface);
  padding: .55rem .85rem; margin-bottom: .45rem;
}
.mv-placement summary {
  cursor: pointer; font-weight: 700; font-size: .86rem; color: var(--mv-text);
  list-style: none;
}
.mv-placement summary::marker, .mv-placement summary::-webkit-details-marker { display: none; }
.mv-placement summary::before { content: "▸ "; color: var(--mv-text-faint); }
.mv-placement details[open] > summary::before { content: "▾ "; }
.mv-placement details[open] > summary { margin-bottom: .5rem; }
.mv-placement ul { margin: .2rem 0 .6rem 0; padding-left: 1.1rem; }
.mv-placement li { font-size: .85rem; line-height: 1.75; color: var(--mv-text); }
.mv-placement p { font-size: .85rem; line-height: 1.7; margin: .1rem 0 .3rem 0; }
.mv-place-sub {
  font-weight: 700; font-size: .78rem; color: var(--mv-text-muted);
  margin: .6rem 0 .1rem 0 !important; letter-spacing: .02em;
}

.mv-pair-title {
  font-family: "JetBrains Mono", SFMono-Regular, Consolas, monospace !important;
  font-size: .82rem; color: var(--mv-text); margin: .55rem 0 .1rem 0;
}
.mv-pair-kr {
  background: var(--mv-accent-weak); border-left: 3px solid var(--mv-accent);
  border-radius: 6px; padding: .55rem .8rem; margin: .5rem 0 .6rem 0;
}
.mv-pair-group { font-weight: 700; font-size: .82rem; margin: .35rem 0 .1rem 0 !important; }
.mv-pair-kr p:first-child { margin-top: 0 !important; }
.mv-pair-kr ul { margin: 0 0 .1rem 0; padding-left: 1.05rem; }
.mv-pair-kr li { font-size: .8rem; line-height: 1.6; color: var(--mv-text-muted); }

[data-testid="stMarkdownContainer"] h2 {
  font-size: 1.08rem; font-weight: 700; color: var(--mv-text);
  margin: 1.7rem 0 .7rem 0; padding-bottom: .5rem;
  border-bottom: 2px solid var(--mv-text);
}
[data-testid="stMarkdownContainer"] h2:first-child { margin-top: 0; }
[data-testid="stMarkdownContainer"] h3 {
  font-size: .95rem; font-weight: 700; color: var(--mv-accent); margin: 1.1rem 0 .4rem 0;
}
[data-testid="stMarkdownContainer"] table {
  font-size: .86rem; width: 100%; table-layout: fixed; border-collapse: collapse; margin: .4rem 0 1rem 0;
}
[data-testid="stMarkdownContainer"] th {
  background: var(--mv-bg); text-align: left; padding: .5rem .7rem; border: 1px solid var(--mv-border);
}
[data-testid="stMarkdownContainer"] td {
  padding: .5rem .7rem; border: 1px solid var(--mv-border); word-break: break-word; vertical-align: top;
}
[data-testid="stMarkdownContainer"] blockquote {
  margin: .6rem 0 1.1rem 0; padding: .7rem 1rem; background: #FFFBEB; border: 1px solid #FDE68A;
  border-left: 3px solid #D97706; border-radius: 6px; color: #7C2D12; font-size: .86rem; line-height: 1.65;
}
[data-testid="stMarkdownContainer"] blockquote p { margin: 0; }

.mv-step {
  display: flex; align-items: center; gap: .55rem; margin: 1.9rem 0 .7rem 0;
}
.mv-step .num {
  width: 22px; height: 22px; border-radius: 50%; background: var(--mv-text); color: #fff;
  font-size: .72rem; font-weight: 700; display: flex; align-items: center; justify-content: center;
  flex-shrink: 0;
}
.mv-step .label { font-weight: 700; font-size: .92rem; color: var(--mv-text); }
.mv-step .hint { font-size: .78rem; color: var(--mv-text-muted); margin-left: .3rem; }

button[kind="primary"], .stButton > button[kind="primary"] {
  background: var(--mv-text) !important; border: none !important;
  box-shadow: none !important; font-weight: 600 !important;
}
button[kind="primary"]:hover { background: #1E293B !important; }

div[data-baseweb="select"] > div, .stMultiSelect [data-baseweb="select"] > div {
  border-radius: 8px !important; border-color: var(--mv-border) !important;
}

details[data-testid="stExpander"] {
  border: 1px solid var(--mv-border) !important; border-radius: 10px !important;
  margin-bottom: .5rem; box-shadow: none !important; background: var(--mv-surface) !important;
}
details[data-testid="stExpander"] summary { font-size: .83rem; font-weight: 600; color: var(--mv-text); }

[data-testid="stAlert"] { border-radius: 8px; font-size: .85rem; box-shadow: none; }

section[data-testid="stSidebar"] { background: var(--mv-surface); border-right: 1px solid var(--mv-border); }
.mv-side-label {
  font-size: .66rem; letter-spacing: .08em; text-transform: uppercase; color: var(--mv-text-faint);
  font-weight: 700; margin: 1.1rem 0 .4rem 0;
}
.mv-side-kv { display: flex; justify-content: space-between; font-size: .81rem; color: var(--mv-text-muted); padding: .2rem 0; }
.mv-side-kv span:last-child {
  font-family: "JetBrains Mono", SFMono-Regular, Consolas, monospace !important;
  color: var(--mv-text); font-size: .78rem;
}
</style>
"""


def _inject_css() -> None:
    st.markdown(CSS, unsafe_allow_html=True)


def step_header(n: int, label: str, hint: str = "") -> None:
    hint_html = f'<span class="hint">{RG.esc(hint)}</span>' if hint else ""
    st.markdown(
        f'<div class="mv-step"><span class="num">{RG.esc(n)}</span>'
        f'<span class="label">{RG.esc(label)}</span>{hint_html}</div>',
        unsafe_allow_html=True,
    )


def badge_html(category: str, compact: bool = False) -> str:
    return RG.badge_html(category, compact=compact)


@st.cache_resource(show_spinner="검색 인덱스 로딩 중…")
def search_index():
    chunk_ids, texts, meta, vecs = [], [], [], []
    for tag in CORPUS_TAGS:
        full = R.load_corpus(GRAN, corpus_tag=tag)
        dvecs = R.embed_corpus(MODEL, GRAN, full, corpus_tag=tag)
        keep = [i for i, m in enumerate(full.meta) if m["section"] in SECTIONS]
        chunk_ids += [full.chunk_ids[i] for i in keep]
        texts += [full.texts[i] for i in keep]
        meta += [full.meta[i] for i in keep]
        vecs.append(dvecs[keep])
    corpus = R.Corpus(chunk_ids=chunk_ids, texts=texts, meta=meta)
    return (
        corpus,
        R.build_faiss(np.vstack(vecs)),
        R.build_bm25(BM25_TAG, corpus),
        R.boilerplate_penalty_vector(corpus),
    )


@st.cache_resource(show_spinner="임베딩 모델 로딩 중…")
def embedder():
    R.torch_threads()
    from sentence_transformers import SentenceTransformer

    m = SentenceTransformer(R.EMBEDDING_MODELS[MODEL])
    m.max_seq_length = R.MAX_SEQ_LEN
    return m


@st.cache_data
def substances() -> dict[str, str]:
    """CAS -> 한글 물질명 (corpus_tag='service')."""
    with closing(sqlite3.connect(DB_PATH)) as con:
        rows = con.execute(
            "select rc.cas_number, rc.chemical_name from rag_chunks rc "
            "join rag_corpus_membership m on m.cas_number = rc.cas_number "
            "where m.corpus_tag in ({}) group by rc.cas_number order by rc.chemical_name".format(
                ",".join("?" * len(CORPUS_TAGS))
            ),
            CORPUS_TAGS,
        ).fetchall()
    return dict(rows)


@st.cache_data
def registry() -> dict[str, dict]:
    """substance_registry 전체(CAS -> 한글명/영문명/기호/별칭)."""
    cols = ("cas_number", "name_ko", "name_en", "formula", "aliases")
    with closing(sqlite3.connect(DB_PATH)) as con:
        rows = con.execute(f"select {','.join(cols)} from substance_registry").fetchall()
    return {r[0]: dict(zip(cols[1:], r[1:])) for r in rows}


@st.cache_data
def kosha_info() -> dict[str, dict]:
    """CAS -> KOSHA MSDS 등재 정보(msds_chem_id_cache 캐시 읽기 전용).

    갱신은 scripts/1_collect/kosha_registry_lookup.py --fetch 담당.
    """
    with closing(sqlite3.connect(DB_PATH)) as con:
        rows = con.execute(
            "select cas_number, chem_id, chem_name_kor, last_date from msds_chem_id_cache"
        ).fetchall()
    return {r[0]: {"chem_id": r[1], "kosha_name": r[2], "last_date": r[3]} for r in rows}


@st.cache_data
def msds_detail(cas: str) -> pd.DataFrame:
    """CAS -> KOSHA MSDS 상세정보(§2/§3/§9/§10)."""
    with closing(sqlite3.connect(DB_PATH)) as con:
        rows = con.execute(
            "select section, item_name_kor, lev, item_detail from msds_sections "
            "where cas_number=? order by section, ordr_idx",
            (cas,),
        ).fetchall()
    return pd.DataFrame(
        [
            {
                "구분": SECTION_LABEL.get(sec, f"§{sec}"),
                "항목": "  " * (max(lev or 1, 1) - 1) + (item or "-"),
                "내용": (detail or "").replace("|", chr(10)),
            }
            for sec, item, lev, detail in rows
            if detail
        ]
    )


@st.cache_data
def cameo_mapped() -> set[str]:
    """CAMEO 반응성 그룹이 실제로 붙은 CAS 집합."""
    with closing(sqlite3.connect(DB_PATH)) as con:
        out = {
            c
            for (c,) in con.execute(
                "select distinct c.cas_number from chemicals c"
                " join chemical_group_membership m on m.chemical_id = c.chemical_id"
            )
        }
    return out


def retrieve(query: str, topk: int = TOPK) -> list[dict]:
    """자유 텍스트 질의 -> §2·§10 하이브리드 검색 top-k (확장용, 현재 서비스 경로 아님)."""
    corpus, index, bm25, penalty = search_index()
    qvec = embedder().encode([query], normalize_embeddings=True, convert_to_numpy=True).astype("float32")
    d = R.dense_rank(index, qvec, CAND_K)
    b = R.bm25_rank(bm25, [query], CAND_K)
    fused = R.rrf_fuse([d, b], topk, penalty=penalty)[0]
    return [
        {"chunk_id": corpus.chunk_ids[i], "text": corpus.texts[i], **corpus.meta[i]}
        for i in fused
        if i >= 0
    ]


def msds_context(cas_list: list[str]) -> list[dict]:
    """서비스 기본 경로: 주어진 물질들이 가진 §2·§10 청크를 CAS로 직접 조회한다.

    scripts/5_generation/run_cameo_full.py의 pair_chunk_ids()와 동일한 정렬 규칙.
    """
    return RG.msds_context(DB_PATH, cas_list, corpus_tag=SERVICE_CORPUS_TAG)


def pair_context(cas_a: str, cas_b: str) -> list[dict]:
    return RG.pair_context(DB_PATH, cas_a, cas_b, corpus_tag=SERVICE_CORPUS_TAG)


MAX_QUERY_ALIASES = 3


@st.cache_data
def query_aliases() -> dict[str, list[str]]:
    """CAS -> 질의 확장용 별칭 목록."""
    out: dict[str, list[str]] = {}
    with closing(sqlite3.connect(DB_PATH)) as con:
        for cas, chunk_name, kosha_name, name_en, aliases, name_ko in con.execute(
            "select r.cas_number, "
            "       (select rc.chemical_name from rag_chunks rc where rc.cas_number=r.cas_number limit 1), "
            "       c.chem_name_kor, r.name_en, r.aliases, r.name_ko "
            "from substance_registry r left join msds_chem_id_cache c on c.cas_number = r.cas_number"
        ):
            cand = [chunk_name, kosha_name, name_en, aliases]
            seen, picked = {name_ko.lower()}, []
            for x in cand:
                x = (x or "").strip()
                if not x or x.lower() in seen:
                    continue
                seen.add(x.lower())
                picked.append(x)
            out[cas] = picked[:MAX_QUERY_ALIASES]
    return out


def query_term(cas: str, name: str) -> str:
    """질의문에 쓸 물질 표기. 별칭이 있으면 '표준명(별칭, 별칭)'으로 붙인다."""
    extra = [a for a in query_aliases().get(cas, []) if a.lower() != name.lower()]
    return f"{name}({', '.join(extra)})" if extra else name


def explain(cas_a: str, cas_b: str, name_a: str, name_b: str) -> dict:
    """쌍 하나에 대한 cameo_service_v7 요청 payload 생성."""
    return RG.build_pair_v7_request(
        DB_PATH,
        cas_a,
        cas_b,
        name_a,
        name_b,
        query_term_a=query_term(cas_a, name_a),
        query_term_b=query_term(cas_b, name_b),
    )


def render_matrix(verdict, names: dict[str, str]) -> None:
    """N x N 판정 매트릭스를 색상 히트맵 표로 렌더링."""
    lookup: dict[tuple[str, str], str] = {}
    for (a, b), v in zip(itertools.combinations(verdict.inputs, 2), verdict.pair_verdicts):
        lookup[(a, b)] = lookup[(b, a)] = v.category

    labels = [names.get(c, c) for c in verdict.inputs]
    rows = []
    for a in verdict.inputs:
        rows.append(["—" if a == b else lookup[(a, b)] for b in verdict.inputs])
    df = pd.DataFrame(rows, index=labels, columns=labels)

    try:
        style_fn = df.style.map if hasattr(df.style, "map") else df.style.applymap
        styler = style_fn(lambda v: CELL_STYLE.get(v, "")).set_properties(
            **{"text-align": "center", "font-size": "0.8rem", "border-color": "#F0F1F3"}
        )
        st.dataframe(styler, use_container_width=True)
    except Exception:  # noqa: BLE001 - jinja2 등 스타일링 의존성 미설치 환경 대비 폴백
        st.dataframe(df, use_container_width=True)


def render_legend() -> None:
    st.markdown(
        " &nbsp; ".join(badge_html(cat) for cat in ("Incompatible", "Caution", "Compatible", "Abstain")),
        unsafe_allow_html=True,
    )


def verdict_rows(verdict, names: dict[str, str]) -> list[dict]:
    rows = []
    for (ca, cb), v in zip(itertools.combinations(verdict.inputs, 2), verdict.pair_verdicts):
        rows.append(
            {
                "물질A": names.get(ca, ca),
                "물질B": names.get(cb, cb),
                "판정": CATEGORY_LABEL.get(v.category, v.category),
                "근거등급": v.evidence_grade,
                "_category": v.category,
            }
        )
    return rows


def render_pair_detail(v, name_a: str, name_b: str) -> None:
    """선택한 쌍의 판정 / 한글 풀이 / 근거 원문(접힘)을 XSS-safe하게 렌더링한다."""
    parts = RG.pair_detail_html(v, name_a, name_b)
    st.markdown(parts["header_html"], unsafe_allow_html=True)
    for note_html in parts["abstain_html_list"]:
        st.markdown(note_html, unsafe_allow_html=True)

    if not v.group_pair_details:
        st.caption("참고할 CAMEO 그룹 근거가 없습니다.")
        return

    st.markdown(parts["kr_panel_html"], unsafe_allow_html=True)
    st.markdown(parts["grade_html"], unsafe_allow_html=True)

    with st.expander("근거 원문(영문) →"):
        for r in v.reasons:
            st.caption(r)
        for d in v.group_pair_details:
            st.markdown(f"**{d.group_a_name} × {d.group_b_name}** — {d.category}")
            extra = ", ".join(
                x
                for x in (
                    d.description,
                    f"hazard={d.hazard_codes}" if d.hazard_codes else None,
                    f"gas={d.gas_products}" if d.gas_products else None,
                )
                if x
            )
            if extra:
                st.caption(extra)
    st.caption("※ CAMEO 68그룹 매트릭스 용어를 그대로 옮긴 것으로, 단독 최종 판단 근거로 쓸 수 없습니다.")


def admin_tree() -> dict[str, dict[str, str]]:
    """실제 활성 런타임 파이프라인 설정을 정확하게 표시한다."""
    n_sub = len(substances())
    return {
        "Model": {
            "Generation Model": L.MODEL,
            "Reasoning Effort": L.REASONING_EFFORT,
            "Max Tokens": str(L.MAX_TOKENS),
        },
        "Evidence Lookup": {
            "Active Path": "CAS 직접 DB 조회 (SQL)",
            "Section": "§" + " / §".join(map(str, sorted(SECTIONS))),
            "Third-Party Noise": "0.0% (검색 미사용)",
        },
        "Prompt": {
            "Generation Prompt": PROMPT_VERSION,
            "Message Format": "system + user (v7 검증 경로)",
        },
        "Corpus": {
            "Corpus Version": " + ".join(CORPUS_TAGS),
            "Substance Count": str(n_sub),
        },
        "Export": {
            "DOCX (python-docx)": "사용 가능" if EX.is_docx_available() else "미설치",
            "PDF (reportlab)": "사용 가능" if EX.is_pdf_available() else "미설치",
        },
        "Offline / Optional": {
            "Free-Text Retrieval": f"{MODEL} dense + BM25 (비활성 확장 경로)",
            "Evaluation": "오프라인 배치 전용 (src/eval_generation.py)",
        },
    }


def render_admin_panel() -> None:
    with st.container(border=True):
        st.markdown(
            '<div class="mv-section-label" style="margin-top:0;">관리자 · 파이프라인 설정 (읽기 전용)</div>',
            unsafe_allow_html=True,
        )
        st.caption("아래 값은 실제 활성 런타임 파이프라인 설정입니다. 이 화면에서 바꿀 수 없습니다.")
        cols = st.columns(3)
        for i, (section, kv) in enumerate(admin_tree().items()):
            with cols[i % 3]:
                st.markdown(f'<div class="mv-side-label">{RG.esc(section)}</div>', unsafe_allow_html=True)
                for k, v in kv.items():
                    st.markdown(
                        f'<div class="mv-side-kv"><span>{RG.esc(k)}</span><span>{RG.esc(v)}</span></div>',
                        unsafe_allow_html=True,
                    )


def generate_final_report(verdict, rows: list[dict], names: dict[str, str]) -> dict:
    """벤치마크 검증된 cameo_service_v7 프롬프트로 최종 보고서를 생성한다."""
    return RG.generate_final_report(
        DB_PATH,
        verdict,
        names,
        query_term_fn=query_term,
    )


def main() -> None:
    st.set_page_config(
        page_title="MSDS 혼재보관 위험성 판정",
        page_icon="🧪",
        layout="wide",
        initial_sidebar_state="collapsed",
    )
    _inject_css()

    head_l, head_r = st.columns([5, 1.4])
    with head_l:
        st.markdown(
            '<div class="mv-header"><div class="mv-logo">SM</div>'
            '<div><p class="mv-title">SMART-MSDS · 물질 조합 안전성 분석</p>'
            "</div></div>",
            unsafe_allow_html=True,
        )
    with head_r:
        st.markdown('<div style="height:.4rem;"></div>', unsafe_allow_html=True)
        b1, b2 = st.columns(2)
        with b1:
            if st.button("관리자", use_container_width=True):
                st.session_state["show_admin"] = not st.session_state.get("show_admin", False)
        with b2:
            db_ok = DB_PATH.exists()
            status_cls = "compatible" if db_ok else "incompatible"
            status_txt = "정상" if db_ok else "DB 없음"
            st.markdown(
                f'<span class="mv-badge mv-badge--{status_cls}">'
                f'<span class="dot"></span>{RG.esc(status_txt)}</span>',
                unsafe_allow_html=True,
            )
    st.markdown('<hr class="mv-divider"/>', unsafe_allow_html=True)

    if st.session_state.get("show_admin"):
        render_admin_panel()

    names = substances()
    reg = registry()
    kosha = kosha_info()
    display_names = {**names, **{cas: r["name_ko"] for cas, r in reg.items()}}

    def _label(cas: str) -> str:
        r = reg.get(cas)
        if not r:
            return f"{names.get(cas, cas)} ({cas})"
        parts = [r["name_ko"]]
        extra = [x for x in (r["name_en"], r["formula"], r["aliases"]) if x]
        if extra:
            parts.append("(" + ", ".join(extra) + ")")
        parts.append(f"[{cas}]")
        return " ".join(parts)

    known_cas = set(reg)
    unlisted = {cas for cas in known_cas if not (kosha.get(cas) or {}).get("chem_id")}
    all_cas = known_cas - unlisted
    labels = {_label(cas): cas for cas in all_cas}
    no_evidence = {cas for cas in all_cas if cas not in names}

    col_a, col_b, col_c = st.columns([1, 2.5, 1.2], gap="medium")

    with col_a:
        step_header(1, "ANALYSIS", "물질 선택")
        with st.container(border=True):
            picked = st.multiselect(
                "물질 선택",
                sorted(labels),
                max_selections=20,
                label_visibility="collapsed",
                placeholder="물질명을 검색해 2종 이상 선택하세요 (예: 에탄올, 질산 …)",
            )
            st.caption(f"2~20종 선택 가능 · 현재 {len(picked)}종 · 선택 가능 {len(all_cas)}종")
            analyze = st.button("분석 시작", type="primary", disabled=len(picked) < 2, use_container_width=True)

    if analyze:
        st.session_state["analyzed_picked"] = picked
        st.session_state.pop("final_report_cache", None)
        st.session_state.pop("pair_v7_cache", None)
        st.session_state.pop("selected_pair", None)
    analyzed = st.session_state.get("analyzed_picked")

    if not analyzed or len(analyzed) < 2 or not set(analyzed) <= set(labels):
        with col_b:
            st.info("왼쪽에서 물질을 2종 이상 선택하고 '분석 시작'을 누르면 최종 보고서가 표시됩니다.")
        with col_c:
            st.caption("분석된 물질쌍이 없습니다.")
        st.markdown('<hr class="mv-divider"/>', unsafe_allow_html=True)
        st.markdown(f'<div class="mv-disclaimer">{RG.esc(DISCLAIMER)}</div>', unsafe_allow_html=True)
        return

    cas_list = [labels[p] for p in analyzed]
    with CompatibilityEngine(str(DB_PATH)) as eng:
        verdict = eng.judge_combination_by_cas(cas_list)

    mapped = cameo_mapped()
    no_ev = [c for c in cas_list if c in no_evidence]
    if [c for c in no_ev if c in mapped]:
        st.caption(
            "검색 근거(MSDS §2/§10 청크) 없음: "
            + ", ".join(display_names.get(c, c) for c in no_ev if c in mapped)
            + " — CAMEO 반응성 그룹 판정은 반영되나 원문 근거는 붙지 않습니다."
        )
    if [c for c in cas_list if c not in mapped]:
        st.caption(
            "CAMEO 반응성 그룹 매핑 없음: "
            + ", ".join(display_names.get(c, c) for c in cas_list if c not in mapped)
            + " — 관련 조합은 Abstain(판정 보류)으로 처리됩니다."
        )

    with st.expander("선택 물질의 KOSHA MSDS 상세정보"):
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "물질": display_names.get(c, c),
                        "CAS": c,
                        "KOSHA 물질명": (kosha.get(c) or {}).get("kosha_name") or "-",
                        "chemId": (kosha.get(c) or {}).get("chem_id") or "-",
                        "MSDS 최종 갱신": (kosha.get(c) or {}).get("last_date") or "-",
                    }
                    for c in cas_list
                ]
            ),
            hide_index=True,
            use_container_width=True,
        )
        st.caption(
            "출처: KOSHA MSDS Open API(getChemList) 조회 결과 캐시. 표시명은 "
            "substance_registry의 표준명을 쓰고 KOSHA 원문명은 대조용으로만 병기한다 — "
            "갱신은 scripts/1_collect/kosha_registry_lookup.py --fetch"
        )

        detail_target = st.selectbox(
            "상세정보를 볼 물질",
            cas_list,
            format_func=lambda c: display_names.get(c, c),
            key="msds_detail_target",
        )
        detail = msds_detail(detail_target)
        st.markdown(
            f'<div class="mv-section-label">{RG.esc(display_names.get(detail_target, detail_target))} '
            f"· MSDS 상세</div>",
            unsafe_allow_html=True,
        )
        if detail.empty:
            st.caption(
                "KOSHA MSDS 상세정보가 없습니다(미등재 물질). "
                "판정은 CAMEO 반응성 그룹 근거로만 이뤄집니다."
            )
        else:
            for label in detail["구분"].unique():
                st.caption(label)
                st.dataframe(
                    detail.loc[detail["구분"] == label, ["항목", "내용"]],
                    hide_index=True,
                    use_container_width=True,
                    column_config={"내용": st.column_config.TextColumn(width="large")},
                )
            st.caption(
                "출처: KOSHA MSDS Open API getChemDetail02/03/09/10 — "
                "갱신은 scripts/1_collect/kosha_msds_collector.py"
            )

    rows = verdict_rows(verdict, display_names)
    pairs = list(itertools.combinations(verdict.inputs, 2))

    def fmt(p: tuple[str, str]) -> str:
        return f"{display_names.get(p[0], p[0])} × {display_names.get(p[1], p[1])}"

    worst_idx = max(range(len(pairs)), key=lambda i: verdict.pair_verdicts[i].category == verdict.category)

    with col_b:
        step_header(2, "FINAL REPORT", f"최종 결과 보고서 · {PROMPT_VERSION}")
        with st.container(border=True):
            st.markdown(badge_html(verdict.category), unsafe_allow_html=True)
            cache_key = tuple(cas_list)
            report_cache = st.session_state.setdefault("final_report_cache", {})
            cached_report = report_cache.get(cache_key)

            gen = st.button(
                "다시 생성" if cached_report else "최종 보고서 생성", type="primary", use_container_width=True
            )
            if gen:
                with st.spinner("cameo_service_v7 기반 최종 보고서 생성 중…"):
                    report_cache[cache_key] = cached_report = generate_final_report(verdict, rows, display_names)

            if cached_report:
                if cached_report["error"]:
                    st.error(f"LLM 호출 실패: {cached_report['error']}")
                else:
                    st.markdown(
                        '<div class="mv-section-label" style="margin-top:1rem;">SMART-MSDS 최종 분석 결과</div>',
                        unsafe_allow_html=True,
                    )
                    # XSS 방지: LLM 생성 마크다운은 절대로 unsafe_allow_html=True로 렌더링하지 않는다.
                    st.markdown(cached_report["content"])
                    st.markdown(
                        '<div class="mv-section-label">물질 배치 판정 완료</div>'
                        + RG.placement_html(cached_report["plan"]),
                        unsafe_allow_html=True,
                    )
                    st.markdown(
                        '<div class="mv-section-label">판정 기준 및 참고사항</div>'
                        f'<div class="mv-disclaimer">{RG.esc(JUDGEMENT_BASIS)}</div>',
                        unsafe_allow_html=True,
                    )
                    ctxs = cached_report["contexts"]
                    by_cas: dict[str, list] = {}
                    for n, c in enumerate(ctxs, 1):
                        by_cas.setdefault(c["cas_number"], []).append((n, c))
                    st.markdown(
                        f'<div class="mv-section-label">근거 원문 · MSDS {RG.esc(len(ctxs))}건</div>',
                        unsafe_allow_html=True,
                    )
                    for cas, items in by_cas.items():
                        nums = ", ".join(str(n) for n, _ in items)
                        label = display_names.get(cas, items[0][1]["chemical_name"])
                        with st.expander(f"{label} · [근거 {nums}]"):
                            for n, c in items:
                                sec = SECTION_LABEL.get(c["section"], "§" + str(c["section"]))
                                st.caption(f"[근거 {n}] {sec} · {c['chunk_id']}")
                                st.text(c["text"])

                    dl1, dl2, dl3 = st.columns(3)
                    with dl1:
                        st.download_button(
                            "매핑 CSV 다운로드",
                            pd.DataFrame(rows).drop(columns="_category").to_csv(index=False).encode("utf-8-sig"),
                            file_name="msds_verdict_matrix.csv",
                            mime="text/csv",
                            use_container_width=True,
                        )
                    with dl2:
                        if EX.is_docx_available():
                            st.download_button(
                                "DOCX 다운로드",
                                EX.build_docx_bytes(EX.export_text(cached_report), rows),
                                file_name="msds_final_report.docx",
                                mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                                use_container_width=True,
                            )
                        else:
                            st.button("DOCX 미설치", disabled=True, use_container_width=True, help="pip install python-docx")
                    with dl3:
                        if EX.is_pdf_available():
                            st.download_button(
                                "PDF 다운로드",
                                EX.build_pdf_bytes(EX.export_text(cached_report), rows),
                                file_name="msds_final_report.pdf",
                                mime="application/pdf",
                                use_container_width=True,
                            )
                        else:
                            st.button("PDF 미설치", disabled=True, use_container_width=True, help="pip install reportlab")
            else:
                st.caption(
                    f"'최종 보고서 생성'을 누르면 벤치마크 검증된 {PROMPT_VERSION} 프롬프트 기반 "
                    "조합 상세 설명 · 분리 필요 관계 · 물질 배치 판정 보고서가 생성됩니다."
                )

            if len(verdict.inputs) > 2:
                with st.expander("전체 반응 매트릭스 보기"):
                    render_legend()
                    render_matrix(verdict, display_names)

    with col_c:
        step_header(3, "PAIR INSPECTOR", "분석된 물질쌍")
        with st.container(border=True):
            st.markdown(
                '<div class="mv-section-label" style="margin-top:0;">분석된 물질쌍</div>',
                unsafe_allow_html=True,
            )
            selected = st.session_state.get("selected_pair")
            if selected not in pairs:
                selected = pairs[worst_idx]
            for i, (ca, cb) in enumerate(pairs):
                v = verdict.pair_verdicts[i]
                label = f"{SEVERITY_DOT.get(v.category, '⚪')} {fmt((ca, cb))}"
                if st.button(
                    label,
                    key=f"pair_{ca}_{cb}",
                    use_container_width=True,
                    type="primary" if (ca, cb) == selected else "secondary",
                ):
                    selected = (ca, cb)
                    st.session_state["selected_pair"] = selected

            st.markdown('<hr class="mv-divider"/>', unsafe_allow_html=True)
            st.markdown(
                '<div class="mv-section-label" style="margin-top:0;">선택한 물질쌍</div>',
                unsafe_allow_html=True,
            )
            sel_idx = pairs.index(selected)
            sel_a, sel_b = selected
            name_a = display_names.get(sel_a, sel_a)
            name_b = display_names.get(sel_b, sel_b)
            render_pair_detail(verdict.pair_verdicts[sel_idx], name_a, name_b)

            pair_v7_cache = st.session_state.setdefault("pair_v7_cache", {})
            pair_exp = pair_v7_cache.get(selected)
            if st.button("이 쌍 v7 설명 생성", key=f"v7_btn_{sel_a}_{sel_b}", use_container_width=True):
                with st.spinner(f"{name_a} × {name_b} ({PROMPT_VERSION}) 설명 생성 중…"):
                    pair_v7_cache[selected] = pair_exp = RG.explain_pair_v7(
                        DB_PATH,
                        sel_a,
                        sel_b,
                        name_a,
                        name_b,
                        query_term_a=query_term(sel_a, name_a),
                        query_term_b=query_term(sel_b, name_b),
                    )
            if pair_exp:
                if pair_exp["error"]:
                    st.error(f"설명 생성 실패: {pair_exp['error']}")
                else:
                    # XSS 방지: LLM 생성 텍스트는 안전 마크다운으로만 출력
                    st.markdown(pair_exp["content"])

    st.markdown('<hr class="mv-divider"/>', unsafe_allow_html=True)
    st.markdown(f'<div class="mv-disclaimer">{RG.esc(DISCLAIMER)}</div>', unsafe_allow_html=True)


def _run_self_check() -> None:
    """LLM 호출 없이 CAMEO 판정 + CAS 직접조회 + 배치 + Export 경로를 점검한다."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    n = substances()
    cas_a, cas_b = "7646-85-7", "7697-37-2"
    got = explain(cas_a, cas_b, n[cas_a], n[cas_b])
    assert got["cameo"].category == "Incompatible", got["cameo"].category
    assert got["prompt_version"] == PROMPT_VERSION == "cameo_service_v7"
    ids = [c["chunk_id"] for c in got["contexts"]]
    assert ids, "근거가 비어있음"
    assert all(c["cas_number"] in (cas_a, cas_b) for c in got["contexts"]), f"제3물질 청크 혼입: {ids}"
    assert {f"sec::{cas_a}::2", f"sec::{cas_b}::2"} <= set(ids), f"§2 누락: {ids}"
    assert "[CAMEO 반응성 그룹 조회" in got["prompt"], "프롬프트에 CAMEO 컨텍스트 누락"
    assert n[cas_a] in got["query"], "질의문이 frozen 이름을 쓰지 않음"
    logger.info("OK: %s %d chunks (제3물질 0, 양쪽 §2 포함)", got["cameo"].category, len(ids))

    reg = registry()
    display = {**n, **{c: r["name_ko"] for c, r in reg.items()}}
    assert all(display[c] == r["name_ko"] for c, r in reg.items()), "registry 표시명 미적용"
    d = msds_detail(cas_a)
    assert set(d["구분"]) == set(SECTION_LABEL.values()), sorted(set(d["구분"]))
    logger.info("OK: 표시명 %s | 상세 %d행", display[cas_a], len(d))

    k = kosha_info()
    known = set(reg)
    unlisted = {c for c in known if not (k.get(c) or {}).get("chem_id")}
    assert unlisted, "미등재 집합이 비어있음"
    with closing(sqlite3.connect(DB_PATH)) as con:
        n_reg_view = con.execute("select count(*) from substance_status where in_registry=1").fetchone()[0]
        expect_service = con.execute(
            "select count(*) from substance_status where service_eligible=1 and chunks_ready=1"
        ).fetchone()[0]
    assert len(reg) == n_reg_view, f"Registry 조회와 VIEW 불일치: {len(reg)} vs {n_reg_view}"
    assert len(n) == expect_service, f"service 코퍼스 불일치: {len(n)} vs {expect_service}"

    served = set(reg) - unlisted
    mapped_served = served & cameo_mapped()
    combo_cas = sorted(mapped_served)[:6]
    ctxs = msds_context(combo_cas)
    with CompatibilityEngine(str(DB_PATH)) as eng:
        cv = eng.judge_combination_by_cas(combo_cas)
    plan = RG.placement_plan(cv, ctxs, display)
    assert RG.placement_html(plan).count("<details") == 3
    if EX.is_docx_available():
        assert len(EX.build_docx_bytes("## 1. 요약\n\n테스트", [])) > 1000
    if EX.is_pdf_available():
        assert len(EX.build_pdf_bytes("## 1. 요약\n\n테스트", [])) > 500
    logger.info("OK: self-check 완료 (%d종, prompt=%s)", len(combo_cas), PROMPT_VERSION)


if __name__ == "__main__":
    if "--check" in sys.argv:
        _run_self_check()
    else:
        main()
