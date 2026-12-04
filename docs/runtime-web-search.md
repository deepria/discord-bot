# Runtime clock and live-information routing

일반 Discord 답변은 항상 앱이 제공하는 **현재 기준 시각**을 전달하고, 현실 세계의 현재 상태에
따라 답이 달라지는지 답변 모델이 판단해 provider의 웹 검색 기능을 사용합니다.
검색이 켜져 있으면 모든 일반 답변에 도구를 제공하며, 키워드로 검색을 강제하거나 차단하지 않습니다.
`CHAT_WEB_SEARCH=false`면 외부 검색만 끄며, 현재 날짜·시각 context는 계속 제공합니다.

## Runtime context

각 답변에는 다음 값을 system instruction으로 전달합니다.

- 현재 ISO datetime과 요일
- 현재 시간대 구분 (`새벽` / `아침` / `오전` / `오후` / `저녁` / `밤`)
- 현재 계절 (`봄` / `여름` / `가을` / `겨울`)
- 평일/주말 구분
- `RUNTIME_TIMEZONE` (기본 `Asia/Seoul`)
- `RUNTIME_LOCALE` (기본 `ko-KR`)
- 선택적 `RUNTIME_DEFAULT_LOCATION`
- 기본 지역이 설정된 일반 대화에서는 캐시된 현재 날씨 스냅샷

따라서 `지금 몇 시야?`, `오늘 무슨 요일이야?` 같은 질문은 검색 없이 런타임 clock으로
답합니다. 또한 단순 잡담에서도 사용자의 상태·일정·행동과 자연스럽게 관련될 때는 시간대·요일·계절을
반영할 수 있습니다. 예를 들어 아침에 `너무 졸려`라고 하면 현재 시점에 맞는 반응을 할 수 있지만,
관련 없는 답변마다 시간이나 계절을 반복해서 언급하지 않도록 지시합니다. 제공된 현재 시점과
모순되는 시간대 표현을 만들지 않습니다.

`RUNTIME_DEFAULT_LOCATION`은 날씨·교통·영업시간처럼 사용자가 지역을 생략한 경우의 fallback일
뿐이며 실제 사용자 위치로 취급하지 않습니다. 기본 지역도 없으면 지역을 추측하지 않고 필요한
위치를 물어보도록 지시합니다.

## Ambient weather context

`RUNTIME_DEFAULT_LOCATION`이 설정되어 있으면 일반 잡담(`InformationRoute.GENERAL`)에서만 현재
날씨를 보조 환경 context로 준비합니다. 위치 문자열은 Open-Meteo Geocoding API로 좌표화하고,
Forecast API의 current weather에서 다음 항목을 가져옵니다.

- 날씨 상태(WMO weather code를 짧은 한국어 표현으로 변환)
- 기온 / 체감온도
- 습도
- 최근 강수량
- 10 m 풍속
- 낮/밤 여부

날씨 스냅샷은 프로세스 메모리에 **20분 TTL**로 캐시합니다. 갱신 실패 시 답변 자체는 실패시키지
않고 해당 턴에는 ambient weather를 생략하며, 60초 동안 재시도를 억제합니다. 따라서 Discord
메시지마다 외부 날씨 요청을 보내지 않습니다.

이 정보는 사용자의 외출·복장·피로·일정 같은 현실 대화와 관련 있을 때만 자연스럽게 활용하고,
매 답변에 날씨를 억지로 언급하지 않도록 지시합니다. 또한 기본 지역의 날씨를 사용자의 실제 현재
위치라고 단정하거나, 밀레니엄 같은 세계관 내부 장소의 환경으로 옮겨 쓰지 않습니다.

사용자가 `지금 날씨 어때?`처럼 최신 현실 정보를 직접 묻는 경우에는 기존 freshness/web-search
경로가 우선합니다. ambient weather는 그런 요청을 대신하는 정확성 경로가 아니라, 일반 대화에
현실감을 더하기 위한 저비용 보조 context입니다.

`RUNTIME_DEFAULT_LOCATION`을 비우면 ambient weather 네트워크 호출도 발생하지 않습니다.

현재 구현은 Open-Meteo의 geocoding/forecast API와 날씨 데이터를 사용합니다. Open-Meteo 및
원 데이터 제공자에 대한 attribution 요구사항은 Open-Meteo의 CC BY 4.0 라이선스 정책을 따릅니다:
https://open-meteo.com/

## 모델의 검색 판단

`CHAT_WEB_SEARCH=true`이면 답변 모델에 항상 검색 도구를 선택 사항으로 제공합니다.
별도 분류 모델을 호출하거나 `tool_choice=required`를 설정하지 않습니다. 모델은 현재 질문,
최근 대화, 기억, 설정집, 런타임 시각을 함께 보고 검색할지 직접 결정합니다.

- 잡담·역할극·일반적인 활동 제안과 제공된 자료만으로 충분한 질문은 바로 답합니다.
- 최신 외부 사실이나 추가 검증이 필요하면 검색합니다.
- 출처 확인 요청은 의도를 파악해 필요한 외부 자료를 확인합니다.
- 지역·대상이 불분명하면 검색 전에 질문할 수 있습니다.
- 사적인 대화 내용과 개인 식별정보를 외부 검색어로 보내지 않습니다.

`오늘은 뭐하지`, `오늘은뭐하지`, `다음 주는 뭐하지`를 문장별 예외로 등록하지 않습니다.
`오늘`, `다음 주`라는 표현 자체는 검색의 근거가 아닙니다.

기존 `freshness`와 information route 분류는 자료 검색·답변 문맥·모델 tier 평가에 남아 있지만,
검색 도구 가용성이나 검색 실행을 결정하지 않습니다. 로컬 설정집과 허가된 과거 대화 조회 도구도
웹 검색과 함께 제공할 수 있습니다. 과거 대화의 조회 권한·범위 검증은 그대로 적용합니다.

검색 결과는 자동으로 lore나 memory에 저장하지 않습니다. 세계관 질문에서는 한국 공식 → 다른
공식 → 게임 데이터/스크립트 전사 → 정리형 위키 → 커뮤니티 순으로 우선하며, 로컬 카논과 검색
결과 하나가 충돌한다고 기존 카논을 바로 덮어쓰지 않습니다.

## Vision input과의 관계

비전 입력은 freshness/information routing의 새 route가 아닙니다. 현재 호출 메시지에 이미지가
있으면 기존 텍스트 질문과 함께 시각 입력이 전달되고, routing은 별도로 필요한 사실 출처를 결정합니다.

예를 들어 다음 요청은 이미지와 web을 동시에 사용할 수 있습니다.

```text
[가게 사진 첨부]
리오야 여기 지금 열었어?
```

이 경우 이미지는 장소나 간판을 해석하는 자료이고, `지금 열었어?`는 현재 영업 상태에 의존하므로
모델이 검색 도구 사용을 선택할 수 있습니다. 반대로 `이 이모지 무슨 표정 같아?`처럼
현재 이미지 자체만 보면 되는 요청은 웹 검색을 요구하지 않습니다.

비전의 현재 범위와 저장 경계는 [`vision-input.md`](vision-input.md)를 참고하세요.

## Provider mapping

공통 `web_search` 요청은 provider adapter가 변환합니다.

- OpenAI: Responses API `web_search`
- Gemini: Google Search
- OpenRouter: 모든 일반 답변에 모델이 선택할 수 있는 `openrouter:web_search`

검색 도구는 `auto`로 제공하며 사용을 강제하지 않습니다. 검색 context는 현재 `low`를 사용합니다.

## 지역 매장과 직전 답변의 검색 기록

`점심 뭐 먹지`에는 메뉴를 제안합니다. 증미역 주변 식당처럼 실제 장소를 요청하면 사용자가
지정한 지역이나 기본 지역에서 검색합니다. 조건 없이 “가게 이름도”, “리스트로”라고 하면
같은 화자가 현재 채널 또는 DM에서 요청한 지역과 메뉴 조건을 이어받습니다. 새 주제가
나오면 이전 조건을 끊습니다. 위치가 비어 있으면 먼저 어느 지역인지 묻습니다.

매장은 실제 검색 기록과 개별 매장 이름·주소에 연결된 제공자 인용이 있을 때만 표시합니다.
메뉴·평점·영업 정보도 해당 항목에 직접 연결된 인용이 필요합니다. 인용이 달린 매장만
보여주고, 검색이 실패하거나 검증 가능한 결과가 없으면 각각의 상태를 알립니다.
검증은 제공자가 반환한 인용 범위와 출처 표시에 기반합니다. 출처 페이지를 다시 열어
영업이나 주소를 별도로 재검증하는 경로는 이번 기능에 포함되지 않습니다.
[OpenAI 검색 인용](https://developers.openai.com/api/docs/guides/tools-web-search) · [Gemini 검색 인용](https://ai.google.dev/gemini-api/docs/google-search?hl=id) · [OpenRouter 검색 사용량](https://openrouter.ai/docs/guides/features/server-tools/web-search#usage-tracking)

“찾아봤어?”는 같은 화자의 같은 채널 또는 DM에서 마지막으로 전달하고 기록한 대화
답변의 검색 결과를 조회합니다. 기억 읽기가 꺼졌거나 검색 실행을 확인할 기록이 없으면
확인할 수 없다고 답합니다. 이 질문에는 새 검색을 실행하지 않습니다.

## 현재 정보의 신뢰 기준

현재 상태를 묻는 질문에서는 검색 결과의 게시·관측·발표 시점을 런타임 기준 시각과 비교하도록
지시합니다. 오래된 자료만 확인되면 이를 현재 값처럼 표현하지 않아야 합니다. 지역 정보는 사용자
또는 설정에서 주어진 지역만 사용하고, 사용자 위치를 추측하지 않습니다.

## Usage telemetry

`UsageLogger`는 freshness 정책을 결정하지 않고 호출 telemetry만 기록합니다.

`data/logs/usage.jsonl`의 각 API row에는 다음 필드가 기록됩니다.

- `web_search_used`: 해당 logical response에서 실제 검색을 사용했는지
- `web_search_calls`: `web_search_call` output item 수 또는 OpenRouter가 보고한 서버 검색 요청 수

`discord-usage.jsonl`에는 한 Discord 응답에 딸린 모든 API 호출의 `web_search_calls` 합계가
기록됩니다. 사용자 메시지, 검색어, 검색 결과 URL은 usage telemetry에 저장하지 않습니다.

## Gemini 429 재시도

직접 REST 호출에서 일시적인 HTTP 429가 발생하면 기본 1초 대기 후 같은 요청을 한 번만
재시도합니다. `Retry-After`(초 또는 HTTP 날짜)와 `google.rpc.RetryInfo.retryDelay`가 있으면
최소 1초와 서버가 지정한 시간 중 가장 긴 시간을 따릅니다. 지정된 대기가 10초를 넘으면
대화 응답을 오래 잡아두거나 서버 지시보다 일찍 재시도하지 않고 기존 오류 경로로 넘깁니다.
명시적인 `quota_exceeded`(일일 한도 초과)는 즉시 재시도하지 않습니다.

두 번째 429는 그대로 오류 처리하며, 키나 프로젝트를 바꿔 우회하지 않습니다.
기존 503·timeout의 fallback 정책은 유지합니다. 로그에는 재시도 대기 시간만 남기며,
요청 본문·인증정보·오류 응답 전문은 추가로 기록하지 않습니다.

참고: [Google 오류 코드](https://aistudio.google.com/docs/api-errors),
[재시도 지침](https://aistudio.google.com/docs/troubleshooting#retry-strategy).
