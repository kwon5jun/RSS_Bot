# summarize.py
# daily.json에 쌓인 하루치 기사를 Claude API로 걸러내고 주제별로 분류한다. 2단계로 처리한다.
#   1단계(요약): 기사마다 사건의 주체·유형·핵심 사건을 한 줄로 정리한다. (EXTRACT_BATCH건씩 나눠 요청)
#   2단계(선별): 1단계 요약을 주체 순으로 정렬해 보내고, 중복/스팸·홍보를 제외한 뒤
#               "@주제 제목"과 기사 번호 목록으로 받는다.
#
# 사용: python summarize.py   (crontab으로 하루 한 번 실행)
# 필요: .env 또는 환경변수에 ANTHROPIC_API_KEY
from datetime import datetime
from pathlib import Path
from typing import List

import anthropic
from pydantic import BaseModel, ValidationError

from util import load_env, load_json, save_json
from daily import DAILY_PATH
from gmail import send_summary_mail
from logger import get_logger

log = get_logger("summarize")

SUMMARY_PATH = "daily_summary.json"

MODEL = "claude-haiku-5-5"

# 추론 강도 (output_config.effort)
#   "low"    : 가장 빠르고 저렴, 생각을 거의 하지 않음
#   "medium" : 기본값 (현재 설정)
#   "high"   : 더 꼼꼼하게 판단, 토큰 사용 증가
#   "xhigh"  : high보다 더 깊게
#   "max"    : 최대 추론, 가장 느리고 비쌈
EFFORT = "medium"

# 응답 최대 토큰 (생각(thinking) 토큰도 여기에 포함된다)
MAX_TOKENS = 16000

# 1단계에서 한 번에 요약할 기사 수 (많을수록 호출 수는 줄지만 응답이 길어진다)
EXTRACT_BATCH = 40

# 1단계 기사 유형
KINDS = ["보안사고", "취약점", "위협동향", "정책규제", "업계동향", "제품홍보", "행사·협약·수상", "인사·부고", "기타"]


# ---------------------------------------------------------------- 1단계: 요약
EXTRACT_PROMPT = f"""당신은 보안·IT 뉴스 편집자입니다.
사용자가 [번호]가 붙은 기사 목록(언론사, 제목, 본문 앞부분)을 보냅니다.
기사마다 아래 세 가지를 정리해 events 배열로 반환하세요. 입력의 모든 기사에 대해 하나씩 만듭니다.

- no: 기사 번호
- entity: 사건의 중심이 되는 기업·기관·서비스 이름 하나. 같은 대상은 기사마다 표기가 달라도
  가장 널리 쓰이는 이름 하나로 통일합니다. (예: "굿닥", "카카오VX", "KISA") 특정 대상이 없으면 "없음"
- kind: 기사 유형. 다음 중 하나: {", ".join(KINDS)}
  업체의 제품·서비스 출시나 기능 소개는 "제품홍보", 행사·전시·MOU·수상·인증은 "행사·협약·수상"입니다.
- event: 무슨 일이 있었는지 핵심 사건을 15단어 이내로. 피해 규모·날짜 같은 수치는 넣지 말고
  사건의 성격만 씁니다. (예: "API 인증 취약점을 악용한 해킹으로 고객 개인정보 유출")"""

EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "events": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "no": {"type": "integer"},
                    "entity": {"type": "string"},
                    "kind": {"type": "string", "enum": KINDS},
                    "event": {"type": "string"},
                },
                "required": ["no", "entity", "kind", "event"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["events"],
    "additionalProperties": False,
}


class Event(BaseModel):
    no: int
    entity: str
    kind: str
    event: str


class Extraction(BaseModel):
    events: List[Event]


# ---------------------------------------------------------------- 2단계: 선별
SELECT_PROMPT = """당신은 보안·IT 뉴스 큐레이터입니다.
사용자가 하루 동안 수집된 기사 목록을 보냅니다. 각 기사는 [번호]와 함께 주체(사건의 중심 기업·기관),
유형, 핵심 사건 요약, 원래 제목으로 이루어져 있고, 같은 주체끼리 모이도록 주체 순으로 정렬되어 있습니다.

아래 기준으로 걸러내고 분류한 결과를 반환하세요.

1. 중복 제외: 주체가 같고 같은 사건을 다룬 기사는 언론사가 달라도 중복입니다.
   피해 규모·인원·날짜 같은 수치나 표현이 기사마다 달라도 같은 사건이면 중복으로 봅니다.
   (언론사마다 집계 시점과 출처가 달라 수치가 다르게 보도되는 경우가 많습니다)
   먼저 주체가 같은 기사들을 서로 비교하고, 주체 표기가 조금 달라도 같은 대상이면 함께 비교하세요.
   중복 묶음에서는 제목이 가장 구체적이고 정보가 많은 기사 하나만 남기고 나머지는 제외합니다.
   단, 같은 주체라도 서로 다른 사건이면 중복이 아닙니다.
2. 스팸·단순 홍보 제외: 특정 업체의 제품·서비스 출시나 기능 소개, 수상·인증 획득 자랑,
   행사·이벤트·전시 참가 안내, 협약(MOU) 체결 소식처럼 독자에게 새로운 정보나 시사점이 없는
   보도자료성 기사는 제외합니다. 인사·부고 기사도 제외합니다.
3. 가치 있는 기사만 남기고 분류: 1, 2번을 거친 기사 중에서도 독자에게 실질적인 정보 가치가 있는 기사만 남깁니다.
   보안 사고·침해, 취약점, 위협·공격 동향, 정책·규제 변화, 업계에 영향을 주는 동향 분석이 이에 해당합니다.
   정보 가치가 낮거나 위 범주에 해당하지 않는 기사는 제외합니다.
   남긴 기사는 주제별로 분류합니다. 분류의 제목 앞에는 반드시 @를 붙입니다. (예: "@보안 사고·침해")
   주제 제목은 짧은 명사구로 쓰고, 기사가 없는 주제는 만들지 마세요.

출력 형식: lines 배열에 분류 제목과 기사 번호를 순서대로 넣습니다.
- 분류 제목: "@주제 제목"
- 기사 번호: 그 분류에 속한 기사의 번호만 숫자 문자열로 (예: "12")
예) ["@보안 사고·침해", "3", "17", "@취약점", "8", "@정책·규제", "25"]
각 기사 번호는 한 번만, 입력에 있는 번호만 사용하세요."""

SELECT_SCHEMA = {
    "type": "object",
    "properties": {"lines": {"type": "array", "items": {"type": "string"}}},
    "required": ["lines"],
    "additionalProperties": False,
}


class Selection(BaseModel):
    lines: List[str]  # "@주제 제목" 또는 기사 번호


# ---------------------------------------------------------------- 공통
_token_total = {"input": 0, "output": 0, "calls": 0}


def log_usage(response, label: str) -> None:
    """API 응답의 토큰 사용량을 로그로 남긴다. (출력 토큰에는 thinking 토큰이 포함됨)"""
    usage = response.usage
    input_tokens = usage.input_tokens or 0
    output_tokens = usage.output_tokens or 0
    cache_write = getattr(usage, "cache_creation_input_tokens", None) or 0
    cache_read = getattr(usage, "cache_read_input_tokens", None) or 0
    total = input_tokens + cache_write + cache_read + output_tokens
    _token_total["input"] += input_tokens + cache_write + cache_read
    _token_total["output"] += output_tokens
    _token_total["calls"] += 1
    log.info(
        f"[{label}] 토큰 사용량: 입력 {input_tokens:,} / 출력 {output_tokens:,} "
        f"(캐시 쓰기 {cache_write:,} / 캐시 읽기 {cache_read:,}) / 합계 {total:,} "
        f"[model={response.model}, stop_reason={response.stop_reason}, request_id={response._request_id}]"
    )


def call_claude(client: anthropic.Anthropic, system: str, content: str, schema: dict, model_cls, label: str):
    """구조화된 출력(JSON 스키마)으로 요청하고, 사용량을 먼저 기록한 뒤 응답을 검증해 반환한다."""
    # messages.parse는 응답이 잘리면 토큰 사용량을 남기기 전에 예외를 내므로 create 후 직접 검증한다.
    response = client.messages.create(
        model=MODEL,
        max_tokens=MAX_TOKENS,
        output_config={
            "effort": EFFORT,
            "format": {"type": "json_schema", "schema": schema},
        },
        system=system,
        messages=[{"role": "user", "content": content}],
    )

    log_usage(response, label)

    if response.stop_reason == "refusal":
        raise RuntimeError(f"[{label}] Claude가 요청을 거절했습니다: {response.stop_details}")
    if response.stop_reason == "max_tokens":
        raise RuntimeError(f"[{label}] 응답이 max_tokens에서 잘렸습니다. MAX_TOKENS를 늘리거나 EFFORT를 낮추세요.")

    text = next((b.text for b in response.content if b.type == "text"), "")
    try:
        return model_cls.model_validate_json(text)
    except ValidationError as e:
        raise RuntimeError(f"[{label}] 응답 JSON 형식 오류: {e}") from e


# ---------------------------------------------------------------- 1단계 처리
def build_extract_prompt(items: list, start: int) -> str:
    """기사에 순번(start부터)을 붙여 1단계 입력을 만든다."""
    lines = []
    for n, item in enumerate(items, start=start):
        lines.append(
            f"[{n}] ({item.get('source', '')}) {item.get('title', '')}\n"
            f"{item.get('description', '')}"
        )
    return "\n\n".join(lines)


def extract_events(client: anthropic.Anthropic, items: list) -> dict:
    """1단계: 기사별 주체·유형·핵심 사건을 {번호: Event}로 반환한다. 빠진 기사는 제목으로 대신한다."""
    events = {}
    batches = (len(items) + EXTRACT_BATCH - 1) // EXTRACT_BATCH
    for b in range(batches):
        start = b * EXTRACT_BATCH + 1
        chunk = items[start - 1:start - 1 + EXTRACT_BATCH]
        label = f"1단계 요약 {b + 1}/{batches}"
        try:
            result = call_claude(
                client, EXTRACT_PROMPT, build_extract_prompt(chunk, start),
                EXTRACT_SCHEMA, Extraction, label,
            )
        except (anthropic.APIError, RuntimeError) as e:
            # 이 묶음은 건너뛰고 계속 진행 (해당 기사들은 아래에서 제목으로 대신함)
            log.error(f"[{label}] 실패, 기사 {start}~{start + len(chunk) - 1}번은 제목으로 대신하고 계속 진행: "
                      f"{type(e).__name__}: {e}")
            continue
        for ev in result.events:
            if start <= ev.no < start + len(chunk):
                events.setdefault(ev.no, ev)

    missing = [n for n in range(1, len(items) + 1) if n not in events]
    if missing:
        log.warning(f"1단계 요약에서 빠진 기사 {len(missing)}건은 제목으로 대신합니다: {missing}")
        for n in missing:
            events[n] = Event(no=n, entity="없음", kind="기타", event=items[n - 1].get("title", ""))
    return events


# ---------------------------------------------------------------- 2단계 처리
def build_select_prompt(items: list, events: dict) -> str:
    """1단계 요약을 주체 순으로 정렬해 2단계 입력을 만든다. (같은 회사 기사가 붙어 있어야 중복 비교가 쉽다)"""
    order = sorted(events, key=lambda n: (events[n].entity.replace(" ", "").lower(), events[n].kind, n))
    lines = []
    for n in order:
        ev = events[n]
        lines.append(
            f"[{n}] 주체: {ev.entity} | 유형: {ev.kind} | 사건: {ev.event}\n"
            f"    제목: ({items[n - 1].get('source', '')}) {items[n - 1].get('title', '')}"
        )
    return "\n".join(lines)


def parse_lines(lines: List[str], total: int) -> List[dict]:
    """@로 시작하는 줄은 주제 제목, 나머지는 기사 번호로 해석해 [{topic, numbers}]로 묶는다."""
    groups = []
    seen = set()
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if line.startswith("@"):
            groups.append({"topic": line[1:].strip() or "기타", "numbers": []})
            continue
        try:
            n = int(line.strip("[]# "))
        except ValueError:
            continue  # 숫자도 주제도 아닌 줄은 무시
        if not 1 <= n <= total or n in seen:
            continue  # 범위 밖 번호와 중복 번호 제거
        seen.add(n)
        if not groups:
            groups.append({"topic": "기타", "numbers": []})  # 주제 제목 없이 나온 번호
        groups[-1]["numbers"].append(n)
    return [g for g in groups if g["numbers"]]


# 2단계 실패 시 1단계 유형으로 대신 분류할 때 제외할 유형과 주제 이름
FALLBACK_EXCLUDE = {"제품홍보", "행사·협약·수상", "인사·부고"}
FALLBACK_TOPICS = {
    "보안사고": "보안 사고·침해", "취약점": "취약점", "위협동향": "위협·공격 동향",
    "정책규제": "정책·규제", "업계동향": "업계 동향", "기타": "기타",
}


def fallback_groups(events: dict) -> List[dict]:
    """2단계가 실패했을 때 1단계 유형으로 분류한다. (홍보·행사·인사 유형 제외, 중복 확인 없음)"""
    groups = []
    for kind, topic in FALLBACK_TOPICS.items():
        numbers = sorted(n for n, ev in events.items() if ev.kind == kind)
        if numbers:
            groups.append({"topic": topic, "numbers": numbers})
    return groups


def select_articles(client: anthropic.Anthropic, items: list) -> tuple:
    """1단계 요약 후 2단계 선별을 거쳐 ([{topic, numbers}], 안내 문구)를 반환한다.

    2단계가 실패하면 중단하지 않고 1단계 유형으로 대신 분류하며, 안내 문구에 그 사실을 담는다.
    """
    _token_total.update(input=0, output=0, calls=0)

    events = extract_events(client, items)
    note = ""
    try:
        result = call_claude(
            client, SELECT_PROMPT, build_select_prompt(items, events),
            SELECT_SCHEMA, Selection, "2단계 선별",
        )
        groups = parse_lines(result.lines, len(items))
    except (anthropic.APIError, RuntimeError) as e:
        log.error(f"[2단계 선별] 실패, 1단계 유형으로 대신 분류하고 계속 진행: {type(e).__name__}: {e}")
        groups = fallback_groups(events)
        note = "AI 선별 단계에 실패해 기사 유형별로 자동 분류했습니다. 중복 기사가 포함될 수 있습니다."

    log.info(
        f"토큰 사용량 합계: 호출 {_token_total['calls']}회, 입력 {_token_total['input']:,} / "
        f"출력 {_token_total['output']:,} / 합계 {_token_total['input'] + _token_total['output']:,}"
    )
    return groups, note


def main():
    log.info("===== 기사 선별/메일 전송 시작 =====")
    load_env()
    if not Path(DAILY_PATH).exists():
        log.warning(f"{DAILY_PATH} 파일이 없습니다.")
        return
    daily = load_json(DAILY_PATH)
    items = daily.get("items", [])
    if not items:
        log.warning("daily.json에 기사가 없습니다.")
        return
    log.info(f"{daily.get('date')} 기사 {len(items)}건을 {MODEL}(effort={EFFORT})로 선별 요청")

    client = anthropic.Anthropic()  # ANTHROPIC_API_KEY 환경변수 사용
    try:
        groups, note = select_articles(client, items)
    except Exception as e:
        # 단계별 실패는 select_articles 안에서 처리하므로, 여기는 예상하지 못한 오류만 해당
        log.exception(f"선별 중 예상하지 못한 오류: {type(e).__name__}: {e}")
        return

    # 반환받은 번호 -> 제목, description, 링크 (주제별)
    topics = [
        {
            "topic": g["topic"],
            "items": [
                {
                    "title": items[n - 1].get("title", ""),
                    "description": items[n - 1].get("description", ""),
                    "link": items[n - 1].get("link", ""),
                }
                for n in g["numbers"]
            ],
        }
        for g in groups
    ]
    count = sum(len(t["items"]) for t in topics)
    summary = {
        "date": daily.get("date"),
        "created_at": datetime.now().strftime("%Y-%m-%d_%H:%M:%S"),
        "total": len(items),
        "count": count,
        "topics": topics,
    }
    if note:
        summary["note"] = note
    save_json(summary, SUMMARY_PATH)
    log.info(f"{daily.get('date')}: {len(items)}건 중 {count}건, {len(topics)}개 주제로 선별 -> {SUMMARY_PATH}")
    for t in topics:
        log.info(f"  @{t['topic']}: {len(t['items'])}건")

    try:
        send_summary_mail(summary)
        log.info("메일 전송 완료")
    except Exception as e:
        log.error(f"메일 전송 실패: {type(e).__name__}: {e}")
    log.info("===== 기사 선별/메일 전송 종료 =====")


if __name__ == "__main__":
    main()
