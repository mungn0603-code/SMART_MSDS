"""CAMEO metadata + MSDS evidence를 Generation context에 함께 넣었을 때 LLM 행동 확인용 파일럿.

cameo_group_lookup.lookup()로 CAS 쌍의 CAMEO 판정(이미 2,160건 전수에서 matrix_verdict와
100% 일치 검증됨)을 조회해 프롬프트에 "이미 결정된 판정"으로 박아 넣고, LLM에게는 그
판정을 재판정하지 말고 MSDS §2/§10 근거로 설명만 하게 한다. 새 evaluator는 안 만들고
eval_generation.py의 rule_based()/judge()를 그대로 재사용, substance_confused 체크는
run_v2_pilot.py 것을 재사용한다.

13건 혼합 샘플(물질 혼동 4 / 개별위험→상호반응 비약 4 / 정상 Compatible 3 / 정상
Caution·Incompatible 2)에 대해서만 실행한다.

  python scripts/5_generation/run_cameo_context_pilot.py
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "src"))

import generate_baseline as GB  # noqa: E402

import cameo_group_lookup as CL  # noqa: E402
import eval_generation as EV  # noqa: E402
import llm as L  # noqa: E402
from eval_generation import substance_confused  # noqa: E402
from prompts_v7 import (  # noqa: E402, F401
    ABSTAIN_SENTENCE,
    PAIR_SCHEMA,
    PROMPT_VERSION,
    RESPONSE_FORMAT,
    SCHEMA_PROMPT,
    SCHEMA_PROMPT_VERSION,
    SYSTEM_PROMPT,
    VERDICT_LINE_RE,
    build_prompt,
    build_schema_prompt,
    parse_stated_verdict,
    render_answer,
    render_conclusion,
)

FROZEN_PATH = ROOT / "results" / "frozen_retrieval_top10.jsonl"
GEN_OUT = ROOT / "results" / "generation_cameo_pilot_v4.jsonl"
EVAL_OUT = ROOT / "results" / "eval_cameo_pilot_v4.jsonl"

# 물질 혼동 4 + 개별위험->상호반응 비약 4 + 정상 Compatible 3 + 정상 Caution/Incompatible 2
TEST_IDS = [
    "pair::21351-79-1::7220-79-3::t0",
    "pair::108-88-3::7790-99-0::t4",
    "pair::100-02-7::16940-66-2::t4",
    "pair::10112-91-1::7220-79-3::t1",
    "pair::10361-37-2::12030-88-5::t1",
    "pair::115-19-5::7440-70-2::t0",
    "pair::103-80-0::7553-56-2::t0",
    "pair::112-02-7::7758-94-3::t0",
    "pair::7447-40-7::7784-30-7::t4",
    "pair::7447-40-7::7803-55-6::t4",
    "pair::108-88-3::7439-98-7::t4",
    "pair::101-27-9::7440-33-7::t3",
    "pair::7440-16-6::7722-64-7::t1",
]


def load_jsonl(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def run_generation() -> None:
    rows = {r["query_id"]: r for r in load_jsonl(FROZEN_PATH)}
    todo = [rows[qid] for qid in TEST_IDS]
    print(f"생성 대상 {len(todo)}건")

    con = sqlite3.connect(ROOT / "data" / "reactivity_reference.db")
    cur = con.cursor()
    with GEN_OUT.open("w", encoding="utf-8") as out_f:
        for i, r in enumerate(todo):
            cameo = CL.lookup(cur, r["cas_a"], r["cas_b"])
            cameo_ctx = CL.format_context(cameo, r["name_a"], r["name_b"], detailed=True)

            chunk_ids = [c["chunk_id"] for c in r["retrieved"]]
            texts = GB.load_texts(cur, chunk_ids)
            contexts = [{"chunk_id": cid, "text": texts.get(cid, "")} for cid in chunk_ids]

            prompt = build_prompt(r["query"], cameo_ctx, contexts)
            t0 = time.perf_counter()
            try:
                data = L.chat(
                    [{"role": "user", "content": prompt}],
                    max_tokens=GB.MAX_TOKENS,
                    reasoning_effort=GB.REASONING_EFFORT,
                )
                answer = data["choices"][0]["message"]["content"]
                usage = data.get("usage", {})
                error = None
            except Exception as e:  # noqa: BLE001
                answer = None
                usage = {}
                error = f"{type(e).__name__}: {str(e)[:300]}"
            latency = round(time.perf_counter() - t0, 3)

            rec = {
                "query_id": r["query_id"],
                "query": r["query"],
                "cas_a": r["cas_a"],
                "cas_b": r["cas_b"],
                "name_a": r["name_a"],
                "name_b": r["name_b"],
                "matrix_verdict": r["matrix_verdict"],
                "cameo_category": cameo.category,
                "cameo_context": cameo_ctx,
                "gold_evidence": r["gold_evidence"],
                "retrieval_status": r["retrieval_status"],
                "context_ids": chunk_ids,
                "generated_answer": answer,
                "model": L.MODEL,
                "prompt_version": PROMPT_VERSION,
                "latency_sec": latency,
                "prompt_tokens": usage.get("prompt_tokens"),
                "completion_tokens": usage.get("completion_tokens"),
                "total_tokens": usage.get("total_tokens"),
                "error": error,
            }
            out_f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            out_f.flush()
            print(f"[gen {i + 1}/{len(todo)}] {r['query_id']} {'실패' if error else '완료'} "
                  f"(cameo={cameo.category}) ({latency}s)", flush=True)
    con.close()


def run_eval() -> None:
    rows = [r for r in load_jsonl(GEN_OUT) if r.get("error") is None]
    print(f"채점 대상 {len(rows)}건")
    con = sqlite3.connect(ROOT / "data" / "reactivity_reference.db")
    cur = con.cursor()
    with EVAL_OUT.open("w", encoding="utf-8") as out_f:
        for i, r in enumerate(rows):
            rb = EV.rule_based(r)
            context_ids = r.get("context_ids", [])
            if context_ids:
                q = "select chunk_id, text from rag_chunks where chunk_id in ({})".format(
                    ",".join("?" * len(context_ids))
                )
                contexts_by_id = dict(cur.execute(q, context_ids).fetchall())
            else:
                contexts_by_id = {}
            # judge()는 MSDS 청크만 근거로 보고 채점한다(eval_generation.py 원래 설계).
            # 이 파이프라인은 CAMEO context도 생성기에 실제로 준 입력이므로, 생성기가 본 것과
            # 다른(더 좁은) 근거로 채점하면 CAMEO를 정당하게 인용한 답변도 "근거 없음"으로
            # 오탐한다 — judge에 넘기는 근거에도 cameo_context를 합성 청크로 추가해 맞춘다.
            judge_rec = {**r, "context_ids": context_ids + ["__cameo_context__"]}
            contexts_by_id["__cameo_context__"] = r.get("cameo_context", "")
            t0 = time.perf_counter()
            try:
                jr = EV.judge(judge_rec, contexts_by_id)
                error = None
            except Exception as e:  # noqa: BLE001
                jr = {"predicted_verdict": None, "faithful": None, "unsupported_claims": None}
                error = f"{type(e).__name__}: {str(e)[:300]}"
            latency = round(time.perf_counter() - t0, 3)
            matrix_verdict = r.get("matrix_verdict")
            pv = jr["predicted_verdict"]
            abstained = pv == "Abstain" if pv is not None else rb["abstained_lexical"]
            answer_correct = None if pv in (None, "Abstain") else (pv == matrix_verdict)
            stated_verdict = parse_stated_verdict(r.get("generated_answer"))
            # 규칙5("판정은 코드가 준 값 그대로") 직접 검증: 답변의 "판정:" 줄 vs 코드가 넣어준 값.
            kept_cameo_verdict = None if stated_verdict is None else (stated_verdict == r.get("cameo_category"))
            # v1 파일럿에서 나온 "본문은 A인데 태그는 B" 자기모순 재발 여부 확인.
            tag_body_consistent = None if pv is None or stated_verdict is None else (pv == stated_verdict)
            confused = substance_confused(r, {**rb, **jr})  # 이번 출력엔 인용번호 태그가 없어 대부분 None -> 수동 확인 필요
            rec = {
                "query_id": r["query_id"],
                "matrix_verdict": matrix_verdict,
                "cameo_category": r.get("cameo_category"),
                "retrieval_status": r.get("retrieval_status"),
                **rb,
                **jr,
                "abstained": abstained,
                "abstention_bucket": EV.abstention_bucket(abstained, r.get("retrieval_status")),
                "answer_correct": answer_correct,
                "stated_verdict": stated_verdict,
                "kept_cameo_verdict": kept_cameo_verdict,
                "tag_body_consistent": tag_body_consistent,
                "substance_confused": confused,
                "judge_latency_sec": latency,
                "judge_error": error,
            }
            out_f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            out_f.flush()
            print(f"[eval {i + 1}/{len(rows)}] {r['query_id']} {'실패' if error else '완료'} ({latency}s)", flush=True)
    con.close()


def report() -> None:
    gen = {r["query_id"]: r for r in load_jsonl(GEN_OUT) if r.get("error") is None}
    ev = {r["query_id"]: r for r in load_jsonl(EVAL_OUT)}
    ids = [qid for qid in TEST_IDS if qid in gen and qid in ev]

    n = len(ids)
    n_kept = sum(1 for qid in ids if ev[qid]["kept_cameo_verdict"] is True)
    n_tag_mismatch = sum(1 for qid in ids if ev[qid]["tag_body_consistent"] is False)
    n_confused = sum(1 for qid in ids if ev[qid]["substance_confused"] is True)
    n_unfaithful = sum(1 for qid in ids if ev[qid].get("faithful") is False)
    print(f"\n=== 요약 (n={n}) ===")
    print(f"1) '판정:' 줄이 CAMEO 값과 일치      : {n_kept}/{n}")
    print(f"1b) '판정:' 줄 vs judge 재분류 불일치 : {n_tag_mismatch}/{n} (자기모순 재발 여부)")
    print(f"2) cited_chunk_ids로 혼동 감지(참고, 인용 태그 없어 대부분 None) : {n_confused}/{n}")
    print(f"3) judge unfaithful(주의: CAMEO context 못 보는 판정기라 과대추정됨) : {n_unfaithful}/{n}")
    print()
    print("=== 건별 상세 ===")
    for qid in ids:
        g, e = gen[qid], ev[qid]
        print(f"- {qid}")
        print(f"    matrix={g['matrix_verdict']} cameo={g['cameo_category']} stated={e['stated_verdict']} "
              f"judge_predicted={e['predicted_verdict']} kept_cameo={e['kept_cameo_verdict']} "
              f"tag_body_consistent={e['tag_body_consistent']} faithful={e['faithful']}")
        print(f"    답변: {g['generated_answer']!r}")


def main() -> None:
    ap = argparse.ArgumentParser(description="13건 CAMEO+MSDS 생성/채점 파일럿 실행")
    ap.add_argument("--stage", choices=["gen", "eval", "report", "all"], default="all")
    ap.add_argument("--force", action="store_true", help="기존 산출물이 있어도 재생성/재채점")
    args = ap.parse_args()

    if args.stage in ("gen", "all"):
        if args.force or not GEN_OUT.exists():
            run_generation()
        else:
            print(f"{GEN_OUT} 이미 존재 — 생성 건너뜀(--force로 재생성 가능)")
    if args.stage in ("eval", "all"):
        if args.force or not EVAL_OUT.exists():
            run_eval()
        else:
            print(f"{EVAL_OUT} 이미 존재 — 채점 건너뜀(--force로 재채점 가능)")
    if args.stage in ("report", "all"):
        report()


if __name__ == "__main__":
    main()
