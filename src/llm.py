"""LLM 클라이언트 — Upstage Solar (solar-pro3, reasoning)

전 파이프라인의 유일한 LLM 호출 경로다. 설명 생성(Generation)과 채점(Judge)이 같은
모델을 쓴다 — docs/GENERATION.md.

  모델      : solar-pro3 (128k ctx, reasoning_effort: high)
  엔드포인트 : https://api.upstage.ai/v1/chat/completions (OpenAI 호환)
  인증      : .env 의 UPSTAGE_API_KEY (gitignore 대상. 원문은 코드/로그/출력 어디에도 남기지 않음)

연결 점검:
    python src/llm.py --check
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import random
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent

INVOKE_URL = "https://api.upstage.ai/v1/chat/completions"
MODEL = "solar-pro3"
MAX_TOKENS = 8192  # 호출부가 명시 override 함(생성 8192 / judge 400). 여기 값은 fallback
REASONING_EFFORT = "high"

# 2026-08-29: Generation/Judge 기준 모델을 NVIDIA NIM
# (nvidia/nemotron-3-nano-omni-30b-a3b-reasoning)에서 Upstage Solar 로 교체했다.


def _load_dotenv(path: Path = ROOT / ".env") -> None:
    """이미 설정된 환경변수는 덮어쓰지 않음 (수집기와 동일 규약)."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = (x.strip() for x in line.split("=", 1))
        if k and v and k not in os.environ:
            os.environ[k] = v


def _ensure_ca_bundle() -> None:
    """Windows 환경에서 커스텀 로컬 루트 CA 번들이 존재할 때만 선택적으로 적용한다.

    Linux/macOS 또는 번들이 없는 환경에서는 시스템 기본 CA 저장소를 그대로 사용한다.
    SSL 검증은 절대 비활성화하지 않는다.
    """
    if sys.platform != "win32" or "SSL_CERT_FILE" in os.environ:
        return
    try:
        bundle = Path.home() / ".cache" / "win_ca_bundle.pem"
        if bundle.is_file():
            os.environ["SSL_CERT_FILE"] = str(bundle)
            os.environ.setdefault("REQUESTS_CA_BUNDLE", str(bundle))
    except OSError as exc:
        logger.debug("Optional Windows CA bundle lookup skipped: %s", exc)


def api_key() -> str:
    _load_dotenv()
    # .env 표기 흔들림 흡수: Upstage 공식 표기는 UPSTAGE_API_KEY, 로컬은 UPSTAGE_APIKEY.
    key = os.environ.get("UPSTAGE_API_KEY") or os.environ.get("UPSTAGE_APIKEY")
    if not key:
        raise SystemExit(
            "UPSTAGE_API_KEY 가 없음. 프로젝트 루트 .env 에 아래 한 줄을 추가하세요.\n"
            "  UPSTAGE_API_KEY=<발급받은 키>\n"
            ".env 는 이미 .gitignore 에 등록되어 있습니다."
        )
    return key


def key_fingerprint() -> str:
    """키 원문 대신 로그·보고에 쓸 지문. 길이 + sha256 앞 10자리."""
    k = api_key()
    return f"len={len(k)} sha256={hashlib.sha256(k.encode()).hexdigest()[:10]}"


def chat(
    messages: list[dict],
    *,
    model: str = MODEL,
    max_tokens: int = MAX_TOKENS,
    reasoning_effort: str | None = REASONING_EFFORT,
    response_format: dict | None = None,
    timeout: int = 180,
) -> dict:
    """단발 호출. 스트리밍은 쓰지 않는다(평가 배치 용도라 불필요).

    urllib 사용: requests 미설치 환경에서도 돌게 하고, 의존성을 늘리지 않는다.
    model: 기본값은 이 파일의 MODEL(현재 Generation/Large Judge용). Small Judge처럼
    다른 모델을 같은 엔드포인트/키로 호출할 때만 override.
    reasoning_effort: Upstage 문서 기준 "minimal"/"low"/"medium"/"high".
    solar-pro3는 컨텍스트 잔여량 기준 동적 추론 예산(high=60%, medium=30%, low=추론 없음).
    temperature/top_p는 보내지 않는다 — 모델 기본값(0.8/0.95)을 그대로 쓴다.
    None이면 payload에서 reasoning_effort를 빼고 보낸다(모델 기본 minimal).
    """
    _ensure_ca_bundle()
    payload = {
        "messages": messages,
        "model": model,
        "max_tokens": max_tokens,
        "stream": False,
    }
    if reasoning_effort is not None:
        payload["reasoning_effort"] = reasoning_effort
    if response_format is not None:
        payload["response_format"] = response_format
    req = urllib.request.Request(
        INVOKE_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key()}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    # 일시적 서버 과부하(5xx)/rate limit(429) 및 네트워크 오류(URLError/TimeoutError) 재시도.
    # 그 외 HTTP 4xx 오류는 즉시 올린다.
    max_attempts = 6
    for attempt in range(max_attempts):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or attempt == max_attempts - 1:
                raise
            retry_after = e.headers.get("Retry-After") if e.headers else None
            try:
                wait = float(retry_after) if retry_after else 2**attempt * 3
            except ValueError:
                wait = 2**attempt * 3
            wait += random.uniform(0, wait * 0.5)
            logger.warning("LLM HTTP %s (attempt %d/%d); retrying in %.1fs", e.code, attempt + 1, max_attempts, wait)
            time.sleep(wait)
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt == max_attempts - 1:
                raise
            wait = 2**attempt * 3 + random.uniform(0, 2**attempt * 1.5)
            logger.warning(
                "LLM network/timeout error %s (attempt %d/%d); retrying in %.1fs",
                type(e).__name__,
                attempt + 1,
                max_attempts,
                wait,
            )
            time.sleep(wait)


def ask(prompt: str, **kw) -> str:
    """본문 텍스트만 반환. reasoning 계열 모델이라 추론부는 분리해 버린다."""
    data = chat([{"role": "user", "content": prompt}], **kw)
    return data["choices"][0]["message"]["content"]


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="연결 점검(키 원문 미출력)")
    ap.add_argument("--prompt", help="단발 질의")
    args = ap.parse_args()

    if args.check:
        logger.info("모델      : %s", MODEL)
        logger.info("엔드포인트 : %s", INVOKE_URL)
        logger.info("API 키    : %s", key_fingerprint())  # 원문 아님
        try:
            out = ask("한 단어로만 답하시오: 물의 화학식은?", max_tokens=2048, reasoning_effort="low")
            logger.info("응답      : %s", out.strip()[:200])
            logger.info("연결 정상")
        except Exception as e:  # noqa: BLE001
            logger.error("연결 실패 : %s: %s", type(e).__name__, str(e)[:300])
            raise SystemExit(1) from e
    elif args.prompt:
        logger.info("%s", ask(args.prompt))
    else:
        ap.print_help()


if __name__ == "__main__":
    main()

