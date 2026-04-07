# CLAUDE.md — 공공데이터 활용사례 스크래퍼/뷰어

## 프로젝트 개요
공공데이터포털(data.go.kr)의 공공데이터 활용사례 3,462건을 전량 수집하여
SQLite에 저장하고, Flask 웹앱으로 검색·탐색하는 도구.

## 파일 구조
```
govExample/
├── scraper.py          # 스크래퍼 (목록 + 상세 + 이미지 수집)
├── app.py              # Flask 뷰어 (API + HTML 서빙)
├── templates/
│   └── index.html      # 단일 페이지 SPA (검색, 필터, 모달)
├── requirements.txt    # requests, lxml, flask
├── data/
│   └── data.db         # SQLite DB (스크래핑 후 자동 생성, .gitignore)
└── static/             # (현재 비어 있음, 필요 시 CSS/JS 분리용)
```

## DB 스키마

### `cases` 테이블
| 컬럼 | 타입 | 설명 |
|---|---|---|
| sn | TEXT PK | 사례 고유번호 (prcuseCaseSn) |
| title | TEXT | 서비스명 |
| category | TEXT | 분류 (농축수산, 보건의료 등) |
| svc_type | TEXT | 개발유형 (모바일앱, 웹사이트 등) |
| summary | TEXT | 목록 설명 |
| reg_date | TEXT | 등록일 (YYYY-MM-DD) |
| thumb_url | TEXT | 썸네일 원본 URL |
| thumb_data | BLOB | 썸네일 이미지 바이너리 |
| detail_html | TEXT | 상세 페이지 정제된 HTML |
| detail_text | TEXT | 상세 페이지 텍스트 (FTS5용) |
| scraped | INTEGER | 상세 수집 여부 (0/1) |

### `detail_images` 테이블
| 컬럼 | 타입 | 설명 |
|---|---|---|
| id | INTEGER PK | 자동 증가 |
| sn | TEXT | cases.sn 참조 |
| url | TEXT | 이미지 원본 URL |
| data | BLOB | 이미지 바이너리 |

### `cases_fts` 가상 테이블
- FTS5 전문검색 인덱스 (unicode61 토크나이저, 한국어 지원)
- content table: `cases`
- 스크래핑 완료 후 `INSERT INTO cases_fts(cases_fts) VALUES('rebuild')` 로 인덱스 재빌드

## 사이트 HTML 구조 (파악된 내용)

### 목록 페이지
- URL: `GET https://www.data.go.kr/tcs/puc/selectPublicUseCaseListView.do?pageIndex=N`
- 페이지당 8건, 총 약 433페이지
- 총 건수 패턴: `<strong>3,462</strong>건`
- 카드 구조:
  ```html
  <li>
    <a href="javascript:fn_view('숫자')">
      <div class="img"><img src="/cmm/cmm/fileDownload.do?..." alt="제목"></div>
      <span class="labelset brown">카테고리</span>
      <span class="labelset bg-gray float-r">서비스유형</span>
      <p class="tit">제목</p>
      <p class="txt">설명</p>
      <p class="date">등록일</p>
    </a>
  </li>
  ```

### 상세 페이지
- URL: `POST https://www.data.go.kr/tcs/puc/selectPublicUseCaseView.do`
- 파라미터: `prcuseCaseSn=숫자`
- 핵심 컨테이너: `form#searchVO` (board-view + 활용 데이터 + 기타정보 모두 포함)
- 구조:
  ```
  form#searchVO
    div.board-view       → 서비스 설명, 기능 및 서비스화면 (p.title), 이미지(img-slide-area)
    h3.tit               → "활용 데이터"
    div.data-list.v2     → 활용 API 목록 (li > div.tit + div.txt)
    h3.tit               → "기타정보"
    div.data-list.col-2  → 개발자 유형/소재지
  ```

## scraper.py 주요 함수
- `init_db()` — `data/` 디렉토리 자동 생성 + DB 스키마/FTS5/트리거 초기화
- `fetch_list_page(sess, page)` — GET으로 목록 페이지 가져오기
- `parse_list_page(html)` — `<a href="javascript:fn_view(...)">` 탐색으로 8개 항목 파싱
- `fetch_detail(sess, sn)` — POST로 상세 페이지 가져오기
- `parse_detail(html, sn)` — `form#searchVO` 추출, 활용 데이터·기타정보 포함
- `scrape_lists()` — 전체 목록 순회 (재개 지원: `--from-page`)
- `scrape_thumbnails()` — thumb_data가 NULL인 행 순차 다운로드
- `scrape_details()` — scraped=0인 행 상세 수집 (기본 3스레드 병렬)

## scraper.py CLI 옵션
| 옵션 | 설명 |
|---|---|
| (없음) | 전체 수집 (목록 → 썸네일 → 상세 → 인덱스) |
| `--list-only` | 목록 정보만 수집 |
| `--detail-only` | 미수집 상세만 수집 (중단 재개 시) |
| `--rescrape` | 상세 데이터 초기화 후 전체 재수집 |
| `--from-page N` | N페이지부터 목록 수집 재개 |
| `--workers N` | 상세 수집 동시 스레드 수 (기본 3) |
| `--probe` | 첫 페이지 HTML 구조 확인용 |

## app.py CLI 옵션
| 옵션 | 설명 |
|---|---|
| `--host HOST` | 바인드 주소 (기본 127.0.0.1) |
| `--port PORT` | 포트 번호 (기본 5000) |

## app.py API 엔드포인트
| 경로 | 설명 |
|---|---|
| `GET /` | 메인 SPA |
| `GET /api/stats` | 전체/수집완료/카테고리 수 |
| `GET /api/categories` | 카테고리 목록 + 건수 |
| `GET /api/cases` | 검색/필터/페이지네이션 (q, category, sort, order, page, limit) |
| `GET /api/case/<sn>` | 단일 사례 상세 (detail_html, images 포함) |
| `GET /img/thumb/<sn>` | 썸네일 이미지 (DB BLOB 서빙) |
| `GET /img/detail/<id>` | 상세 이미지 (DB BLOB 서빙) |

## 검색 동작 방식
1. FTS5 MATCH 쿼리 시도 → 결과 있으면 사용
2. 결과 없거나 FTS5 오류 → `title LIKE`, `summary LIKE`, `detail_text LIKE` fallback
3. 스크래핑 종료 시 `cases_fts rebuild` 실행 (인덱스 완성)

## 주의사항
- `scrape_details`는 `scraped=0`인 행만 처리하므로 중단 후 재실행해도 안전
- workers 4 이상은 서버 차단 가능성 있음, 기본 3 권장
- `thumb_data`가 NULL이면 app.py는 `thumb_url`(외부 URL)을 그대로 반환
- Windows 환경에서 `print()` 한국어 출력 시 CP949 인코딩 오류 발생 가능 (파일 저장으로 우회)
- `data/data.db`는 .gitignore에 포함 (재생성 가능, 용량 큼)
