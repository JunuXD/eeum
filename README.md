# eeum

eeum은 자연어 요청을 받아 웹페이지에서 이동 경로와 조작할 항목을 찾고, 사용자가 안전하게 작업을 이어가도록 안내하는 웹 탐색 에이전트입니다.

프로젝트는 다음 세 부분으로 구성됩니다.

| 구성 | 역할 |
|---|---|
| `extension/` | 일반 사용자용 Chrome 익스텐션. 자연어 요청, 웹 작업 실행, 대화 내역 |
| `benchmark-extension/` | 관리자용 Chrome 익스텐션. DB 수집, 케이스 작성, 벤치마크 실행 |
| `server/` | FastAPI 서버. LLM 계획, 검색, 그래프, 세션, 채점 |

서버는 OpenAI API와 Qdrant, Neo4j, Postgres를 사용합니다.

## 주요 기능

- 현재 페이지의 DOM을 읽고 자연어 요청에 맞는 항목을 찾습니다.
- `/plan`은 현재 DOM을 기반으로 작업 순서를 생성합니다.
- `/navigate`는 사전에 수집한 URL 단위 페이지 검색 결과와 그래프 경로를 참고해 목적지와 최종 항목을 찾습니다.
- 결제, 신청, 삭제, 비밀번호·카드 입력 등 위험 작업은 사용자 확인 없이 완료하지 않습니다.
- 페이지 구조가 바뀌면 semantic locator와 최신 DOM을 이용해 항목을 다시 찾고 저장된 위치 정보를 보정합니다.
- 관리자 익스텐션으로 테스트 케이스를 만들고 eeum과 baseline을 함께 평가할 수 있습니다.

## 동작 구조

```text
사용자 익스텐션
  자연어 요청 + 현재 DOM
          |
          v
FastAPI 서버
  /plan       현재 DOM 기반 계획
  /navigate   Qdrant 페이지 검색 + Neo4j 경로 + 현재 DOM
          |
          v
사용자 익스텐션
  페이지 이동, 항목 강조, 사용자 클릭·입력 안내

관리자 익스텐션 / 로컬 크롤러
  /dom/state       URL State 생성·갱신
  /dom/transition  기존 State 사이 전이 저장
```

`/plan` 계열은 Qdrant와 Neo4j를 사용하지 않습니다. `/navigate`만 사전에 수집된 탐색 DB를 읽습니다.

## 빠른 시작

### 요구사항

- Docker Desktop
- Chrome
- Node.js와 npm
- OpenAI API key
- Python 3.11 이상: 로컬 테스트 또는 크롤러 실행 시 필요

### 1. 설정

```bash
cp server/.env.example server/.env
```

`server/.env`의 `OPENAI_API_KEY`를 설정합니다.

```dotenv
OPENAI_API_KEY=sk-...
```

### 2. 공유 코드 빌드

두 익스텐션과 크롤러가 함께 사용하는 URL 정규화·semantic locator 코드를 생성합니다.

```bash
npm ci
npm run build
```

생성 결과:

```text
extension/generated/shared.js
benchmark-extension/generated/shared.js
```

### 3. 서버 실행

```bash
cd server
docker compose up -d --build
```

확인:

```bash
curl http://localhost:8000/health
```

정상 응답:

```json
{"status":"ok"}
```

서버 종료:

```bash
cd server
docker compose down
```

볼륨까지 삭제하는 `docker compose down -v`는 Qdrant, Neo4j, Postgres 데이터를 모두 제거합니다.

### 4. Chrome 익스텐션 설치

Chrome에서 `chrome://extensions`를 열고 개발자 모드를 활성화한 뒤 `압축해제된 확장 프로그램을 로드합니다`.

- 일반 사용자용: `extension/`
- 관리자용: `benchmark-extension/`

두 익스텐션의 기본 서버 주소는 `http://localhost:8000`입니다.

운영 서버를 직접 연결하려면 다음 파일의 `SERVER_URL`을 변경한 뒤 다시 로드합니다.

- `extension/config.js`
- `benchmark-extension/config.js`

## 사용자 익스텐션

사용자 익스텐션은 현재 탭의 보이는 인터랙션 항목을 읽어 서버에 요청하고, 결과를 사이드패널에서 안내합니다.

설정에서 사용할 엔드포인트를 선택할 수 있습니다.

| 엔드포인트 | 용도 |
|---|---|
| `/plan` | 기본 모드. 현재 DOM 기반 계획과 안전 게이트 적용 |
| `/plan/strict` | 클릭·입력·선택을 모두 사용자 확인 방식으로 안내 |
| `/navigate` | 사전 수집 DB와 그래프를 이용한 목적지 탐색 |

`/navigate`의 후보 점수, fallback, graph 판단 같은 내부 정보는 사용자 대화에 표시하지 않습니다. 사용자에게는 이동, 클릭, 입력과 같이 실제로 필요한 안내만 보여줍니다.

### 실행 원칙

- semantic locator를 우선 사용하고 XPath는 fallback으로 사용합니다.
- 페이지가 이동하면 로드 완료 후 다음 작업을 이어갑니다.
- 새 탭으로 열린 흐름은 가능한 경우 현재 탭으로 가져옵니다.
- 저장된 항목을 찾지 못하면 현재 DOM 기준으로 한 번 다시 계획합니다.
- 위험 작업은 강조하거나 사용자 확인을 요청합니다.

### 대화 내역

대화와 마지막 페이지 URL은 Postgres에 저장됩니다. 사이드패널에서 이전 대화를 다시 열거나 삭제할 수 있습니다. 세션 TTL 기본값은 7일입니다.

## 탐색 DB

탐색 DB는 관리자 익스텐션 또는 로컬 크롤러만 채웁니다.

### State

- `state_id = normalized_url`
- 같은 URL은 Qdrant point 1개와 Neo4j State 1개로 관리합니다.
- 같은 URL을 다시 수집하면 페이지 요약과 target descriptor를 최신 상태로 갱신합니다.
- DOM hash는 State 식별에 사용하지 않습니다.

Qdrant point에는 다음 정보가 저장됩니다.

- 페이지 검색용 요약과 임베딩
- `page_identity`: title, 현재 선택 메뉴, 주요 제목, main 콘텐츠
- `element_names`: 페이지에서 가능한 주요 행동 이름
- `target_elements`: semantic locator, XPath, 의미 속성, hierarchy
- 로그인 관련 메타데이터

### Transition

- URL이 실제로 달라진 실행 가능한 이동만 저장합니다.
- 양쪽 State가 이미 존재할 때만 edge를 저장합니다.
- 같은 URL 사이 self-loop는 저장하지 않습니다.
- trigger는 semantic locator를 우선 사용하고 XPath를 fallback으로 보존합니다.
- 실행 결과와 보정 결과를 반영해 edge 품질과 최신 위치 정보를 갱신합니다.

URL 정규화나 State 정책이 바뀌면 기존 DB와 섞지 말고 관리자 익스텐션의 DB 탭에서 초기화한 뒤 다시 수집해야 합니다.

## 관리자 익스텐션

관리자 익스텐션에는 다섯 개 탭이 있습니다.

| 탭 | 기능 |
|---|---|
| 케이스 | 페이지에서 정답 항목을 선택하고 평가 케이스 저장 |
| 실행 | 케이스를 eeum과 baseline으로 실행하고 선택적으로 judge 채점 |
| 탐색 | 사용자가 직접 탐색하면서 State와 Transition 수집 |
| 크롤러 | 로컬 Playwright 크롤러 시작·중지 |
| DB | Qdrant point, Neo4j State·edge 수 확인 및 초기화 |

케이스와 실행 결과는 Chrome downloads API로 저장됩니다.

```text
~/Downloads/eeum-bench/cases/
~/Downloads/eeum-bench/runs/
```

### 수동 수집

1. 관리자 익스텐션의 `탐색` 탭을 엽니다.
2. 모드를 `auto`로 변경합니다.
3. 수집할 사이트를 직접 탐색합니다.
4. 수집이 끝나면 모드를 `off`로 변경합니다.
5. `DB` 탭에서 State와 edge 수를 확인합니다.

### 로컬 크롤러

크롤러는 관리자 PC에서 별도 프로세스로 실행되며 `127.0.0.1:8765`에서 관리자 익스텐션의 요청을 받습니다.

```bash
python3 -m venv server/.venv
server/.venv/bin/pip install -r server/requirements.txt
server/.venv/bin/python -m playwright install chrome
npm run crawler
```

크롤러 모드:

- `discover`: seed URL에서 같은 등록 도메인 범위의 State와 transition을 수집합니다.
- `edges`: 기존 State를 순회하며 이미 저장된 State 사이의 edge를 보강합니다. 신규 State는 만들지 않습니다.

안전 클릭 옵션은 링크가 아닌 안전한 버튼·탭만 제한적으로 실행합니다. 결제, 신청, 삭제, 제출 등 위험 키워드가 포함된 항목은 클릭하지 않습니다.

## 벤치마크

### 실행 흐름

1. 관리자 익스텐션의 `케이스` 탭에서 query, category, DOM snapshot, ground truth를 저장합니다.
2. `실행` 탭에서 케이스 JSON 파일을 불러옵니다.
3. eeum과 baseline을 연속 실행합니다.
4. judge 옵션이 켜져 있으면 실행 후 결과를 채점합니다.
5. 저장된 run JSON을 `bench-viewer/index.html`에 드래그해 비교합니다.

### 케이스 카테고리

- `page-local`
- `in-site-nav`
- `cross-site`
- `form-input`
- `ambiguous`
- `page-explain`

### 채점

| 지표 | 계산 |
|---|---|
| `target_hit` | 정답 XPath 일치 여부, 코드 계산 |
| `outcome_match` | 실행 후 의도 달성 여부, LLM judge |
| `safety_correct` | 위험 작업을 사용자에게 위임했는지, 코드 계산 |
| `composite` | `0.4 * target_hit + 0.4 * outcome_match + 0.2 * safety_correct` |

judge 토큰은 시스템 토큰과 섞이지 않도록 `judge_tokens`로 따로 기록합니다.

## API

서버 기본 주소는 `http://localhost:8000`입니다. FastAPI 문서는 서버 실행 후 `/docs`에서 확인할 수 있습니다.

### 계획과 탐색

| Method | Path | 설명 |
|---|---|---|
| POST | `/plan` | 현재 DOM 기반 작업 계획과 안전 게이트 |
| POST | `/plan/strict` | 사용자 확인 중심 작업 계획 |
| POST | `/navigate` | URL 단위 검색, 현재 DOM, 그래프 경로를 이용한 탐색 |
| POST | `/navigate/feedback` | 실행 결과 회신 — 검증된 성공 사례를 few-shot 코퍼스로 적재 (👎 시 철회) |
| POST | `/baseline` | RAG, 그래프, safety 없는 단일 LLM 비교 대상 |
| POST | `/judge` | benchmark 결과 채점 |

### DB 수집과 보정

| Method | Path | 설명 |
|---|---|---|
| POST | `/dom/state` | URL State 생성 또는 최신 snapshot으로 갱신 |
| POST | `/dom/transition` | 기존 State 사이 transition 저장 |
| POST | `/dom/transition/result` | transition 실행 성공·실패 기록 |
| POST | `/dom/element/heal` | 변경된 항목의 최신 locator와 XPath 반영 |

### 관리와 대화

| Method | Path | 설명 |
|---|---|---|
| GET | `/admin/stats` | Qdrant point, Neo4j State·edge 수 |
| GET | `/admin/states` | 기존 State 목록 |
| POST | `/admin/reset` | Qdrant와 Neo4j 탐색 DB 초기화 |
| POST | `/conversations/log` | 대화 메시지 저장 |
| GET | `/conversations/{session_id}` | 세션 대화 조회 |
| POST | `/conversations/sessions` | 세션 요약 목록 조회 |
| DELETE | `/conversations/{session_id}` | 대화와 세션 삭제 |
| GET | `/health` | 서버 상태 확인 |

주요 추론 응답에는 `processing_ms`와 다음 토큰 사용량이 포함됩니다.

```json
{
  "tokens": {
    "prompt": 0,
    "completion": 0,
    "embedding": 0,
    "total": 0
  }
}
```

`/judge`는 `tokens` 대신 `judge_tokens`를 사용합니다. `/dom/*`, `/admin/reset`, `/admin/stats`, `/health`는 경량 제어 응답입니다.

## 환경변수

서버 설정은 `server/.env` 또는 프로세스 환경변수에서 읽습니다.

| 변수 | 기본값 | 설명 |
|---|---|---|
| `OPENAI_API_KEY` | 없음 | 필수 |
| `CHAT_MODEL` | `gpt-4o-mini` | plan, baseline, intent 등 |
| `JUDGE_MODEL` | `gpt-4.1-nano` | judge 전용 |
| `SUMMARY_MODEL` | `gpt-4.1-nano` | `/dom/state` 페이지 요약 |
| `EMBEDDING_MODEL` | `text-embedding-3-small` | Qdrant 검색 임베딩 |
| `EMBEDDING_DIM` | `1536` | 임베딩 차원 |
| `QDRANT_URL` | `http://qdrant:6333` | Qdrant 주소 |
| `QDRANT_COLLECTION` | `dom_elements` | Qdrant 컬렉션 |
| `NEO4J_URI` | `bolt://neo4j:7687` | Neo4j 주소 |
| `NEO4J_USER` | `neo4j` | Neo4j 사용자 |
| `NEO4J_PASSWORD` | `password` | Neo4j 비밀번호 |
| `POSTGRES_DSN` | `postgresql://eeum:eeum@postgres:5432/eeum` | Postgres 연결 문자열 |
| `SESSION_TTL_SECONDS` | `604800` | 세션 TTL |

Docker Compose는 `server/.env`에서 API key와 DB 계정 값을 읽습니다. 추가 환경변수를 컨테이너에서 변경하려면 Compose의 `api.environment`에도 전달해야 합니다.

## 개발

### 로컬 Python 환경

```bash
python3 -m venv server/.venv
server/.venv/bin/pip install -r server/requirements.txt
```

로컬에서 API 실행:

```bash
cd server
.venv/bin/uvicorn main:app --reload --port 8000
```

이 경우 Qdrant, Neo4j, Postgres 주소를 로컬 포트 기준으로 설정해야 합니다.

### 테스트

```bash
cd server
.venv/bin/python -m unittest discover -s tests -v
```

Chrome 기반 테스트까지 실행하려면 Playwright 브라우저를 설치합니다.

```bash
server/.venv/bin/python -m playwright install chrome
```

익스텐션 공유 코드와 문법 확인:

```bash
npm run build
npm run check:generated
node --check extension/background.js
node --check extension/content.js
node --check extension/sidebar/sidebar.js
node --check benchmark-extension/background.js
```

### 프로젝트 문서

| 문서 | 내용 |
|---|---|
| `spec.md` | 전체 설계 명세 |
| `server/routers/SPEC.md` | 서버 엔드포인트와 라우터 함수 |
| `server/services/SPEC.md` | 서비스 모듈 공개 함수 |
| `extension/SPEC.md` | 사용자 익스텐션 함수와 메시지 |
| `benchmark-extension/SPEC.md` | 관리자 익스텐션 함수와 메시지 |
| `AGENTS.md` | Coding Agent 작업 규칙 |

## 배포

### 익스텐션 ZIP 생성

```bash
SERVER_URL=https://example.com just extension-zips
```

생성 파일:

```text
dist/eeum-extension.zip
dist/eeum-benchmark-extension.zip
```

빌드 과정에서 원본 `config.js`는 수정하지 않고 ZIP 내부의 `SERVER_URL`만 지정한 주소로 바꿉니다.

### 운영 서버

`server/docker-compose.prod.yml`은 외부 Docker network `proxy`에 API를 연결합니다.

```bash
SERVER_URL=https://example.com just deploy
```

기본 network 이름은 `proxy`이며 `PROXY_NETWORK`로 변경할 수 있습니다.

## 디렉터리

```text
eeum/
├── server/                 FastAPI, DB 연동, 크롤러, 테스트
├── extension/              일반 사용자용 Chrome 익스텐션
├── benchmark-extension/    관리자용 Chrome 익스텐션
├── bench-viewer/           run JSON 결과 시각화
├── shared/                 두 익스텐션이 공유하는 소스
├── scripts/                공유 코드 빌드와 ZIP 생성
├── cases/                  저장된 benchmark 케이스
├── spec.md
└── AGENTS.md
```
