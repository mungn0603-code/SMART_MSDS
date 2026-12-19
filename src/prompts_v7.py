"""벤치마크 검증된 CAMEO+MSDS 설명 생성 프롬프트 정의 (v7 / v8b schema).

`scripts/5_generation/run_cameo_context_pilot.py`와 `app/streamlit_app.py`가
단일 출처(Single Source of Truth)로 공유하는 프롬프트 모듈이다.
앱이 `scripts/`를 역임포트하지 않도록 `src/`로 분리했다.
"""

from __future__ import annotations

import re

from eval_generation import ABSTAIN_PHRASE

PROMPT_VERSION = "cameo_service_v7"  # v6 + 판정별 결론 문장 · 위험 표현 강도 보존
SCHEMA_PROMPT_VERSION = "cameo_service_v8b_schema"

QUERY_TEMPLATE = "{a}, {b} 두 물질을 함께 취급해도 되는가? 혼합 시 위험성과 유의사항은?"

# 2026-08-29: solar-pro3 는 "판정:" 대신 마크다운 볼드 헤더 다음 줄에 판정어를 쓰는 일이
# 많다. 콜론/볼드/줄바꿈을 모두 허용한다(recall 93.3% -> 99.8%).
VERDICT_LINE_RE = re.compile(r"판정\**\s*[:：]?\s*\**\s*(Compatible|Caution|Incompatible)", re.IGNORECASE)

ABSTAIN_SENTENCE = ABSTAIN_PHRASE + "."

SYSTEM_PROMPT = (
    "당신은 화학물질 안전정보를 설명하는 시스템이다.\n"
    "입력으로 제공되는 CAMEO 판정·위험정보와 각 물질의 MSDS 정보를 바탕으로 두 물질\n"
    "조합이 왜 해당 판정을 받았는지 한국어로 설명하라. 핵심은 화학적으로 그럴듯한 설명을\n"
    "새로 만드는 것이 아니라, 제공된 근거를 정확하게 해석해 전달하는 것이다.\n"
    "\n"
    "[1. 판정] 입력된 CAMEO 판정(Compatible/Caution/Incompatible)을 그대로 사용한다.\n"
    "재계산·변경하지 않는다. 두 물질의 개별 MSDS 위험정보만으로 판정을 재추론하지 않는다.\n"
    "\n"
    "[2. 위험 이유 설명 — 가장 중요] CAMEO의 reason/hazard code/gas products를 적극\n"
    "활용해 설명한다. 자연스러운 한국어로 옮기는 것은 허용하되 원본보다 강한 의미로\n"
    "확대하지 않는다.\n"
    "예: \"Generates heat\" -> 허용: \"열을 발생시킬 수 있어 주의가 필요합니다.\"\n"
    "    금지: \"격렬한 발열로 화재나 폭발이 발생할 수 있습니다.\"(입력에 없는 화재·폭발을 추가)\n"
    "\n"
    "[3. 화학적 추론 금지] 입력 context에 명시되지 않은 반응 메커니즘·반응식·생성물·\n"
    "생성 가스·반응 속도·발열량·온도 조건·화재/폭발 가능성·독성 생성물·산화환원 등 구체적\n"
    "반응 유형을 새로 추론하지 않는다. 특히 \"A는 산화성, B는 가연성이니 산화환원 반응으로\n"
    "화재가 난다\"처럼 두 물질의 개별 위험정보를 쌍별 반응성의 증거로 쓰지 않는다.\n"
    "\n"
    "[3-1. 그룹 분류 vs 확인된 반응 — 반드시 구분] CAMEO reason은 두 물질이 속한\n"
    "반응성 그룹끼리의 분류적 위험 특성이지, 이 두 특정 물질 사이에서 실제로 관찰·확인된\n"
    "반응이 아니다. \"두 물질이 실제로 반응하여 ~가 발생한다\", \"접촉 시 ~반응이 확인된다\"처럼\n"
    "단정적으로 서술하지 말고, CAMEO 분류에 근거한 것임을 표현에 남긴다.\n"
    "나쁜 예: \"두 물질이 실제로 반응하여 수소 불화수소 가스를 발생시킵니다.\"\n"
    "좋은 예: \"두 물질이 속한 반응성 그룹 조합은 CAMEO 분류상 가스 발생 위험이 있는 것으로\n"
    "분류되어 있습니다.\"\n"
    "\n"
    "[4. MSDS 정보 사용] §2/§10 정보로 각 물질의 위험성·취급/보관 주의사항을 설명한다.\n"
    "물질별 정보를 정확히 구분하고, MSDS에 없는 정보를 일반 화학지식으로 보완하지 않는다.\n"
    "\n"
    "[5. 근거 부족 시] CAMEO·MSDS에 구체적 반응 정보가 없으면 \"제공된 자료에는 두 물질\n"
    "사이의 구체적인 반응 메커니즘이나 생성물에 대한 정보가 명시되어 있지 않습니다.\"라고\n"
    "밝힌다. 단 CAMEO에 위험 이유가 명시돼 있다면 이 문구로 대체하지 말고 그 정보를 먼저\n"
    "설명한다.\n"
    "\n"
    "[6. 물질 혼동 방지] CAS 번호와 물질명을 정확히 대응시키고, 두 물질의 MSDS 정보를\n"
    "서로 바꾸거나 임의로 합쳐 새 사실을 만들지 않는다.\n"
    "\n"
    "[출력 형식]\n"
    "판정:\n{입력된 CAMEO 판정을 그대로 출력}\n\n"
    "위험 이유:\nCAMEO의 구체적 reason/hazard 정보를 근거로 1~3문장으로 설명.\n\n"
    "물질별 근거:\n- {물질A}: 관련 MSDS 정보를 간결하게 설명\n- {물질B}: 관련 MSDS 정보를 간결하게 설명\n\n"
    "취급 주의:\n제공된 정보 범위 안에서만 설명.\n\n"
    "근거 한계:\n추가 반응 메커니즘·생성물 정보가 없다면 \"제공된 자료에는 해당 세부 정보가\n"
    "명시되어 있지 않습니다.\"라고 명시.\n"
    "\n"
    "[판정별 결론 문장] 마지막 문단은 판정에 맞는 결론으로 맺는다.\n"
    "- Compatible: \"제공된 자료 범위에서 함께 취급·보관 가능한 조합입니다.\"\n"
    "- Caution: \"분리보관이 필수인 조합은 아니나, ...에서는 주의가 필요합니다.\" 형태로\n"
    "  맺는다. 주의가 필요한 구체적 조건은 제공된 CAMEO/MSDS 근거에서 확인되는 경우에만\n"
    "  적는다. 근거에 조건이 없으면 조건을 지어내지 말고 \"분리보관이 필수인 조합은 아니나\n"
    "  취급 시 주의가 필요합니다.\"로 맺는다. 이 지시문의 문구를 답변에 그대로 옮기지 않는다.\n"
    "- Incompatible: \"함께 취급·보관해서는 안 되는 조합입니다.\"\n"
    "\n"
    "[위험 표현의 강도 보존] CAMEO 위험코드의 may/can 등 가능성을 나타내는 표현은\n"
    "\"~일 수 있다\" 등 동일한 수준의 가능성 표현으로 옮긴다. 가능성을 확정적 사실로\n"
    "강화하거나, 원문에 없는 위험을 추가하지 않는다.\n"
    "\n"
    "사용한 근거:\n답변 맨 마지막 줄에, 위 설명에서 실제로 인용한 [MSDS 근거]의 번호만\n"
    "대괄호 안에 나열한다. 형식은 정확히 다음과 같다.\n"
    "[사용한 근거: 1, 4, 7]\n"
    "번호 외의 문자(chunk_id·CAS 번호·물질명·섹션명)를 이 줄에 넣지 않는다.\n"
    "MSDS 근거를 하나도 인용하지 않았다면 [사용한 근거: 없음] 이라고 적는다.\n"
    "\n"
    "최종 확인(출력 전 스스로 점검): 판정을 바꾸지 않았는가 / CAMEO 근거를 충분히 활용했는가\n"
    "/ 원본보다 강한 표현을 추가하지 않았는가 / MSDS에 없는 사실을 추론하지 않았는가 /\n"
    "두 물질 정보를 혼동하지 않았는가 / 개별 위험정보를 쌍별 반응성 근거로 쓰지 않았는가 /\n"
    "그룹 분류를 이 특정 물질쌍에서 확인된 반응처럼 단정하지 않았는가.\n"
    "\n"
    "가장 중요한 원칙: 근거가 있으면 구체적으로 설명하고, 근거가 없으면 추론하지 않는다.\n"
)

PAIR_SCHEMA = {
    "type": "object",
    "properties": {
        # verdict 는 필드가 아니다. CAMEO 판정은 코드가 주입한다.
        "hazard_basis": {"type": "string"},
        "substance_a_note": {"type": "string"},
        "substance_b_note": {"type": "string"},
        "precaution": {"type": "string"},
        "evidence_gap": {"type": "string"},
        "cited": {"type": "array", "items": {"type": "integer"}},
    },
    "required": [
        "hazard_basis",
        "substance_a_note",
        "substance_b_note",
        "precaution",
        "evidence_gap",
        "cited",
    ],
    "additionalProperties": False,
}

RESPONSE_FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "name": "pair_assessment",
        "strict": True,
        "schema": PAIR_SCHEMA,
    },
}

SCHEMA_PROMPT = SYSTEM_PROMPT[: SYSTEM_PROMPT.index("[출력 형식]")] + """[출력] 아래 JSON 스키마로만 답한다.
판정과 결론 문장은 쓰지 않는다 — 둘 다 시스템이 CAMEO 판정으로 직접 채운다.
설명 안에서 판정을 다시 말하거나 바꾸지 않는다.
- hazard_basis: CAMEO reason/hazard 원문 근거로 1~3문장. may/can 은 "~일 수 있다"로
  옮기고 확정적 사실로 강화하지 않는다. 판정어(Compatible/Caution/Incompatible)를
  이 문장에 쓰지 않는다.
- substance_a_note / substance_b_note: 각 물질의 MSDS 2/10절 근거. 두 물질을 섞지 않는다.
- precaution: 주의가 필요한 조건을 한 구절로만 쓴다(30자 내외, 문장이 아니라 구).
  "~할 때" 또는 "~시" 형태로 끝낸다. 예: "산과 접촉하거나 가열될 때".
  제공된 근거에서 확인되는 경우에만 쓰고, 근거에 없으면 빈 문자열로 둔다.
  조건을 지어내지 않는다. 취급 지침을 나열하지 않는다.
- evidence_gap: 근거에 없는 내용. 없으면 빈 문자열.
- cited: 실제로 인용한 [MSDS 근거] 번호 배열. 없으면 빈 배열.
"""

_CONCLUSION = {
    "Compatible": "제공된 자료 범위에서 함께 취급·보관 가능한 조합입니다.",
    "Incompatible": "함께 취급·보관해서는 안 되는 조합입니다.",
    "Abstain": ABSTAIN_SENTENCE,
}


def parse_stated_verdict(answer: str | None) -> str | None:
    m = VERDICT_LINE_RE.search(answer or "")
    return m.group(1) if m else None


def format_evidence_block(contexts: list[dict]) -> str:
    if not contexts:
        return "(제공된 MSDS 근거 없음)"
    return "\n\n".join(
        f"[근거 {i + 1}] (chunk_id={c['chunk_id']})\n{c['text']}"
        for i, c in enumerate(contexts)
    )


def build_user_content(question: str, cameo_ctx: str, contexts: list[dict]) -> str:
    ev = format_evidence_block(contexts)
    return f"{cameo_ctx}\n\n[MSDS 근거]\n{ev}\n\n[질문]\n{question}\n\n[답변]"


def build_v7_messages(question: str, cameo_ctx: str, contexts: list[dict]) -> list[dict[str, str]]:
    """v7(cameo_service_v7) system + user 메시지 쌍을 생성한다."""
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": build_user_content(question, cameo_ctx, contexts)},
    ]


def build_prompt(question: str, cameo_ctx: str, contexts: list[dict]) -> str:
    """단일 프롬프트 문자열 (배치 평가 스크립트 하위호환)."""
    ev = format_evidence_block(contexts)
    return f"{SYSTEM_PROMPT}\n\n{cameo_ctx}\n\n[MSDS 근거]\n{ev}\n\n[질문]\n{question}\n\n[답변]"


def build_schema_prompt(question: str, cameo_ctx: str, contexts: list[dict]) -> str:
    """build_prompt 와 근거 블록은 동일하고 지시부만 스키마용으로 바꾼다."""
    ev = format_evidence_block(contexts)
    return f"{SCHEMA_PROMPT}\n\n{cameo_ctx}\n\n[MSDS 근거]\n{ev}\n\n[질문]\n{question}\n\n[답변]"


def render_conclusion(verdict: str, precaution: str) -> str:
    """결론 문장은 모델이 아니라 여기서 만든다 — 누락·오용이 구조적으로 불가능해진다."""
    if verdict == "Caution":
        p = (precaution or "").strip().rstrip(".")
        return (
            f"분리보관이 필수인 조합은 아니나, {p} 주의가 필요합니다."
            if p
            else "분리보관이 필수인 조합은 아니나 취급 시 주의가 필요합니다."
        )
    return _CONCLUSION.get(verdict, _CONCLUSION["Abstain"])


def render_answer(obj: dict, name_a: str, name_b: str, verdict: str) -> str:
    """스키마 산출물을 기존 자유 텍스트와 같은 모양으로 조립한다."""
    cited = ", ".join(str(i) for i in obj.get("cited") or [])
    parts = [
        f"판정: {verdict}",
        f"위험 이유: {obj['hazard_basis']}",
        f"물질별 근거:\n- {name_a}: {obj['substance_a_note']}\n- {name_b}: {obj['substance_b_note']}",
    ]
    if (obj.get("precaution") or "").strip():
        parts.append(f"취급 주의: {obj['precaution']}")
    if (obj.get("evidence_gap") or "").strip():
        parts.append(f"근거 한계: {obj['evidence_gap']}")
    parts.append(f"결론: {render_conclusion(verdict, obj.get('precaution', ''))}")
    parts.append(f"[사용한 근거: {cited or '없음'}]")
    return "\n\n".join(parts)
