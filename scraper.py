#!/usr/bin/env python3
"""
공공데이터포털 활용사례 스크래퍼
Usage:
  python scraper.py              # 전체 스크래핑
  python scraper.py --probe      # 첫 페이지 HTML 덤프 (구조 확인용)
  python scraper.py --list-only  # 목록만 수집 (상세/이미지 제외)
  python scraper.py --from-page 50  # 특정 페이지부터 재개
  python scraper.py --workers 3  # 상세 수집 동시 요청 수 (기본 1)
"""

import requests
import sqlite3
import time
import re
import sys
import os
import argparse
import threading
from queue import Queue
from lxml import html as lh
from lxml import etree
from urllib.parse import urljoin, urlparse, parse_qs
from datetime import datetime

BASE = "https://www.data.go.kr"
LIST_URL = BASE + "/tcs/puc/selectPublicUseCaseListView.do"
VIEW_URL = BASE + "/tcs/puc/selectPublicUseCaseView.do"
DB_PATH = os.path.join(os.path.dirname(__file__), "data", "data.db")
ITEMS_PER_PAGE = 8
DELAY = 0.4  # 요청 간격(초)


# ──────────────────────────────────────────────
# DB 초기화
# ──────────────────────────────────────────────

def init_db(path=DB_PATH):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS cases (
            sn          TEXT PRIMARY KEY,
            title       TEXT,
            category    TEXT,
            svc_type    TEXT,
            summary     TEXT,
            reg_date    TEXT,
            thumb_url   TEXT,
            thumb_data  BLOB,
            detail_html TEXT,
            detail_text TEXT,
            scraped     INTEGER DEFAULT 0,
            ts          TEXT DEFAULT (datetime('now','localtime'))
        );

        CREATE TABLE IF NOT EXISTS detail_images (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            sn       TEXT NOT NULL,
            url      TEXT NOT NULL,
            data     BLOB,
            UNIQUE(sn, url)
        );

        CREATE INDEX IF NOT EXISTS idx_category ON cases(category);
        CREATE INDEX IF NOT EXISTS idx_scraped  ON cases(scraped);
        CREATE INDEX IF NOT EXISTS idx_reg_date ON cases(reg_date);
    """)
    # FTS5 전문검색 테이블
    conn.executescript("""
        CREATE VIRTUAL TABLE IF NOT EXISTS cases_fts USING fts5(
            sn UNINDEXED,
            title,
            category,
            summary,
            detail_text,
            content=cases,
            content_rowid=rowid,
            tokenize='unicode61'
        );

        CREATE TRIGGER IF NOT EXISTS cases_ai AFTER INSERT ON cases BEGIN
            INSERT INTO cases_fts(rowid, sn, title, category, summary, detail_text)
            VALUES (new.rowid, new.sn, new.title, new.category, new.summary, new.detail_text);
        END;

        CREATE TRIGGER IF NOT EXISTS cases_ad AFTER DELETE ON cases BEGIN
            INSERT INTO cases_fts(cases_fts, rowid, sn, title, category, summary, detail_text)
            VALUES ('delete', old.rowid, old.sn, old.title, old.category, old.summary, old.detail_text);
        END;

        CREATE TRIGGER IF NOT EXISTS cases_au AFTER UPDATE ON cases BEGIN
            INSERT INTO cases_fts(cases_fts, rowid, sn, title, category, summary, detail_text)
            VALUES ('delete', old.rowid, old.sn, old.title, old.category, old.summary, old.detail_text);
            INSERT INTO cases_fts(rowid, sn, title, category, summary, detail_text)
            VALUES (new.rowid, new.sn, new.title, new.category, new.summary, new.detail_text);
        END;
    """)
    conn.commit()
    return conn


# ──────────────────────────────────────────────
# HTTP 세션
# ──────────────────────────────────────────────

def make_session():
    s = requests.Session()
    s.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Referer": BASE,
        "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
    })
    return s


def safe_get(session, url, params=None, retries=3, timeout=30):
    for i in range(retries):
        try:
            resp = session.get(url, params=params, timeout=timeout)
            resp.raise_for_status()
            return resp
        except Exception as e:
            if i == retries - 1:
                print(f"  [ERR] GET {url} → {e}")
                return None
            time.sleep(2 ** i)


def safe_post(session, url, data=None, retries=3, timeout=30):
    for i in range(retries):
        try:
            resp = session.post(url, data=data, timeout=timeout)
            resp.raise_for_status()
            return resp
        except Exception as e:
            if i == retries - 1:
                print(f"  [ERR] POST {url} → {e}")
                return None
            time.sleep(2 ** i)


# ──────────────────────────────────────────────
# 목록 페이지 파싱
# ──────────────────────────────────────────────

def fetch_list_page(session, page_index):
    """GET 또는 POST 방식으로 목록 페이지 가져오기"""
    params = {
        "pageIndex": str(page_index),
        "searchCondition": "",
        "searchKeyword": "",
    }
    # GET 먼저 시도
    resp = safe_get(session, LIST_URL, params=params)
    if resp is None:
        return None, None
    return resp.text, resp.url


def parse_list_page(html_text):
    """목록 페이지에서 사례 항목 파싱

    실제 HTML 구조:
    <li>
      <a href="javascript:fn_view('1071449')">
        <div class="img"><img src="/cmm/cmm/fileDownload.do?..." alt="제목"></div>
        <span class="labelset brown">카테고리</span>
        <span class="labelset bg-gray float-r">서비스유형</span>
        <p class="tit">제목</p>
        <p class="txt">설명</p>
        <p class="date">등록일</p>
      </a>
    </li>
    """
    tree = lh.fromstring(html_text)
    items = []
    seen_sns = set()

    # href에 fn_view('숫자') 패턴이 있는 <a> 태그 탐색
    for a_el in tree.xpath('//a[contains(@href, "fn_view")]'):
        href = a_el.get("href", "")
        m = re.search(r"fn_view\('(\d+)'\)", href)
        if not m:
            continue
        sn = m.group(1)
        if sn in seen_sns:
            continue
        seen_sns.add(sn)

        # 제목: p.tit
        tit_els = a_el.xpath('.//p[@class="tit"]')
        title = tit_els[0].text_content().strip() if tit_els else ""
        if not title:
            # img alt 속성으로 fallback
            imgs = a_el.xpath('.//img[@alt]')
            title = imgs[0].get("alt", "").strip() if imgs else ""

        # 카테고리: span.labelset (첫 번째, bg-gray 제외)
        category = ""
        for span in a_el.xpath('.//span[contains(@class,"labelset")]'):
            cls = span.get("class", "")
            if "bg-gray" not in cls and "float-r" not in cls:
                category = span.text_content().strip()
                break

        # 서비스 유형: span.labelset.bg-gray
        svc_spans = a_el.xpath('.//span[contains(@class,"bg-gray")]')
        svc_type = svc_spans[0].text_content().strip() if svc_spans else ""

        # 설명: p.txt
        txt_els = a_el.xpath('.//p[@class="txt"]')
        summary = txt_els[0].text_content().strip() if txt_els else ""
        summary = re.sub(r"\s+", " ", summary)[:500]

        # 날짜: p.date
        date_els = a_el.xpath('.//p[@class="date"]')
        reg_date = date_els[0].text_content().strip() if date_els else ""

        # 썸네일: div.img > img
        img_els = a_el.xpath('.//div[@class="img"]/img')
        if not img_els:
            img_els = a_el.xpath('.//img')
        thumb_url = ""
        if img_els:
            src = img_els[0].get("src", "")
            if src:
                if src.startswith("//"):
                    src = "https:" + src
                elif src.startswith("/"):
                    src = BASE + src
                thumb_url = src

        items.append({
            "sn": sn,
            "title": title,
            "category": category,
            "svc_type": svc_type,
            "summary": summary,
            "reg_date": reg_date,
            "thumb_url": thumb_url,
        })

    return items


def get_total_pages(html_text):
    """전체 페이지 수 파악"""
    # 실제 패턴: <strong>3,462</strong>건  또는  총 <strong>3,462</strong>건
    m = re.search(r"<strong>\s*([\d,]+)\s*</strong>\s*건", html_text)
    if m:
        total = int(m.group(1).replace(",", ""))
        return (total + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE, total

    # 패턴2: 총 3,462건
    m = re.search(r"총\s*([\d,]+)\s*건", html_text)
    if m:
        total = int(m.group(1).replace(",", ""))
        return (total + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE, total

    return 433, 3462  # 기본값


# ──────────────────────────────────────────────
# 상세 페이지 파싱
# ──────────────────────────────────────────────

def fetch_detail(session, sn):
    data = {"prcuseCaseSn": sn}
    resp = safe_post(session, VIEW_URL, data=data)
    if resp is None:
        return None
    return resp.text


def parse_detail(html_text, sn):
    """상세 페이지에서 본문 HTML, 텍스트, 이미지 URL 목록 반환

    전체 HTML 구조 (form#searchVO 내부):
      div.board-view
        div.tit-area       : 카테고리 + 제목
        div.info-area      : 개발유형, 서비스URL, 등록일
        div.description-area
          p.title          : "서비스 설명" (섹션 헤더)
          p.reset.txt      : 설명 본문
          p.title          : "기능 및 서비스화면" (섹션 헤더)
          p.reset.txt      : 기능 설명
          div.img-slide-area : 서비스 화면 이미지들
      h3.tit               : "활용 데이터"
      div.data-list.v2     : 활용 API 목록
      h3.tit               : "기타정보"
      div.data-list.col-2  : 개발자 유형/소재지
    """
    if not html_text:
        return "", "", []

    tree = lh.fromstring(html_text)

    # form#searchVO가 board-view + 활용 데이터 + 기타정보를 모두 포함
    content = None
    for sel in [
        '//form[@id="searchVO"]',
        '//*[@id="contents"]',
        '//*[contains(@class,"content-layout")]',
        '//*[contains(@class,"board-view")]',
    ]:
        els = tree.xpath(sel)
        if els:
            content = els[0]
            break

    if content is None:
        body = tree.xpath("//body")
        content = body[0] if body else tree

    # 불필요한 하위 요소 제거
    for bad_sel in [
        './/*[contains(@class,"sns-share")]',
        './/*[contains(@class,"page-move")]',
        './/*[contains(@class,"page-title-area")]',
        './/*[contains(@class,"button-group")]',
        './/*[@class="location"]',
        './/*[@class="reset mb20"]',   # "공공데이터를 활용하여..." 반복 안내 문구
        './/input',
        './/script',
        './/style',
    ]:
        for bad in content.xpath(bad_sel):
            p = bad.getparent()
            if p is not None:
                p.remove(bad)

    detail_html = etree.tostring(content, encoding="unicode", method="html")
    detail_text = content.text_content().strip()
    detail_text = re.sub(r"[ \t]{2,}", " ", detail_text)
    detail_text = re.sub(r"\n{3,}", "\n\n", detail_text)

    # 이미지 URL 수집 (img-slide-area 우선, 아이콘/로고 제외)
    images = []
    seen = set()

    def add_img(src):
        if not src:
            return
        if src.startswith("//"):
            src = "https:" + src
        elif src.startswith("/"):
            src = BASE + src
        if any(x in src.lower() for x in ["blank", "ico_", "icon_", "logo", "btn_", "arrow"]):
            return
        if src not in seen:
            seen.add(src)
            images.append(src)

    for img in content.xpath('.//*[contains(@class,"img-slide-area")]//img'):
        add_img(img.get("src", ""))
    for img in content.xpath(".//img"):
        add_img(img.get("src", ""))

    return detail_html, detail_text, images


# ──────────────────────────────────────────────
# 이미지 다운로드
# ──────────────────────────────────────────────

def download_image(session, url):
    try:
        resp = session.get(url, timeout=20, stream=True)
        if resp.status_code == 200:
            ct = resp.headers.get("content-type", "")
            if "image" in ct or "octet" in ct:
                return resp.content
    except Exception:
        pass
    return None


# ──────────────────────────────────────────────
# DB 저장
# ──────────────────────────────────────────────

_db_lock = threading.Lock()


def upsert_case(conn, item):
    with _db_lock:
        conn.execute("""
            INSERT INTO cases (sn, title, category, svc_type, summary, reg_date, thumb_url)
            VALUES (:sn, :title, :category, :svc_type, :summary, :reg_date, :thumb_url)
            ON CONFLICT(sn) DO UPDATE SET
                title    = excluded.title,
                category = excluded.category,
                svc_type = excluded.svc_type,
                summary  = excluded.summary,
                reg_date = excluded.reg_date,
                thumb_url= excluded.thumb_url
        """, item)
        conn.commit()


def update_thumbnail(conn, sn, data):
    with _db_lock:
        conn.execute("UPDATE cases SET thumb_data=? WHERE sn=?", (data, sn))
        conn.commit()


def update_detail(conn, sn, detail_html, detail_text):
    with _db_lock:
        conn.execute(
            "UPDATE cases SET detail_html=?, detail_text=?, scraped=1 WHERE sn=?",
            (detail_html, detail_text, sn)
        )
        conn.commit()


def insert_image(conn, sn, url, data):
    with _db_lock:
        conn.execute(
            "INSERT OR IGNORE INTO detail_images (sn, url, data) VALUES (?,?,?)",
            (sn, url, data)
        )
        conn.commit()


def get_existing_sns(conn):
    cur = conn.execute("SELECT sn FROM cases")
    return {row[0] for row in cur.fetchall()}


def get_unscraped_sns(conn):
    cur = conn.execute("SELECT sn FROM cases WHERE scraped=0")
    return [row[0] for row in cur.fetchall()]


# ──────────────────────────────────────────────
# 메인 스크래핑 로직
# ──────────────────────────────────────────────

def scrape_lists(conn, sess, from_page=1, probe=False):
    """전체 목록 페이지 순회하며 기본 정보 수집"""
    print(f"\n[1단계] 목록 수집 시작 (from page {from_page})")

    # 첫 페이지로 총 페이지 수 파악
    html_text, _ = fetch_list_page(sess, 1)
    if not html_text:
        print("첫 페이지 로딩 실패")
        return

    if probe:
        # Write probe output to file (Windows 콘솔 인코딩 문제 우회)
        probe_path = os.path.join(os.path.dirname(__file__), "probe.html")
        with open(probe_path, "w", encoding="utf-8") as f:
            f.write(html_text)
        print(f"  HTML 저장됨: {probe_path}")
        print("\n=== PARSED ITEMS ===")
        items = parse_list_page(html_text)
        for i in items:
            safe = {k: (v.encode('utf-8', errors='replace').decode('utf-8') if isinstance(v, str) else v)
                    for k, v in i.items()}
            print(safe)
        return

    total_pages, total_items = get_total_pages(html_text)
    print(f"  총 {total_items}건 / {total_pages}페이지")

    existing = get_existing_sns(conn)
    print(f"  기존 DB: {len(existing)}건")

    new_count = 0
    for page in range(from_page, total_pages + 1):
        if page > 1:
            html_text, _ = fetch_list_page(sess, page)
            if not html_text:
                print(f"  [SKIP] page {page} 로딩 실패")
                continue

        items = parse_list_page(html_text)
        new_on_page = 0
        for item in items:
            if item["sn"] not in existing:
                upsert_case(conn, item)
                existing.add(item["sn"])
                new_on_page += 1
                new_count += 1

        print(f"  page {page:4d}/{total_pages} | 이번 페이지 신규: {new_on_page} | 누적 신규: {new_count}", end="\r")
        time.sleep(DELAY)

    print(f"\n  목록 수집 완료 (신규 {new_count}건)")


def scrape_details(conn, sess, workers=1):
    """상세 페이지 및 이미지 수집"""
    sns = get_unscraped_sns(conn)
    total = len(sns)
    if total == 0:
        print("\n[2단계] 상세 수집: 미수집 항목 없음")
        return

    print(f"\n[2단계] 상세 수집 시작 ({total}건)")
    done = [0]

    def worker(sn_list):
        w_sess = make_session()
        for sn in sn_list:
            try:
                html_text = fetch_detail(w_sess, sn)
                if html_text:
                    detail_html, detail_text, img_urls = parse_detail(html_text, sn)
                    update_detail(conn, sn, detail_html, detail_text)

                    # 상세 이미지 다운로드
                    for url in img_urls:
                        img_data = download_image(w_sess, url)
                        if img_data:
                            insert_image(conn, sn, url, img_data)
                    time.sleep(DELAY)
                else:
                    update_detail(conn, sn, "", "")  # 실패도 마킹

                done[0] += 1
                if done[0] % 10 == 0:
                    print(f"  {done[0]}/{total} 완료...", end="\r")
            except Exception as e:
                print(f"\n  [ERR] sn={sn}: {e}")
                done[0] += 1

    if workers <= 1:
        worker(sns)
    else:
        chunk = len(sns) // workers + 1
        threads = []
        for i in range(workers):
            t = threading.Thread(target=worker, args=(sns[i*chunk:(i+1)*chunk],))
            t.start()
            threads.append(t)
        for t in threads:
            t.join()

    print(f"\n  상세 수집 완료")


def scrape_thumbnails(conn, sess):
    """썸네일 이미지 다운로드"""
    cur = conn.execute("SELECT sn, thumb_url FROM cases WHERE thumb_data IS NULL AND thumb_url != ''")
    rows = cur.fetchall()
    total = len(rows)
    if total == 0:
        return

    print(f"\n[3단계] 썸네일 다운로드 ({total}건)")
    for i, (sn, url) in enumerate(rows):
        data = download_image(sess, url)
        if data:
            update_thumbnail(conn, sn, data)
        if (i + 1) % 50 == 0:
            print(f"  {i+1}/{total}...", end="\r")
        time.sleep(0.1)
    print(f"\n  썸네일 완료")


# ──────────────────────────────────────────────
# 엔트리포인트
# ──────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="공공데이터 활용사례 스크래퍼")
    parser.add_argument("--probe", action="store_true", help="첫 페이지 HTML 구조 출력 후 종료")
    parser.add_argument("--list-only", action="store_true", help="목록만 수집 (상세/이미지 제외)")
    parser.add_argument("--detail-only", action="store_true", help="미수집 상세만 수집")
    parser.add_argument("--rescrape", action="store_true", help="기존 상세 데이터 초기화 후 전체 재수집")
    parser.add_argument("--from-page", type=int, default=1, help="시작 페이지 번호")
    parser.add_argument("--workers", type=int, default=3, help="상세 수집 동시 쓰레드 수 (기본 3)")
    parser.add_argument("--db", default=DB_PATH, help="DB 파일 경로")
    args = parser.parse_args()

    conn = init_db(args.db)
    sess = make_session()

    # 첫 요청으로 쿠키/세션 초기화
    safe_get(sess, BASE + "/index.do")
    time.sleep(0.5)

    if args.probe:
        scrape_lists(conn, sess, probe=True)
        return

    if args.rescrape:
        print("기존 상세 수집 데이터 초기화 중...")
        conn.execute("UPDATE cases SET scraped=0, detail_html=NULL, detail_text=NULL")
        conn.execute("DELETE FROM detail_images")
        conn.commit()
        print(f"  완료 — 상세 재수집을 시작합니다")

    if not args.detail_only and not args.rescrape:
        scrape_lists(conn, sess, from_page=args.from_page)
        if not args.list_only:
            scrape_thumbnails(conn, sess)

    if not args.list_only:
        scrape_details(conn, sess, workers=args.workers)

    # FTS5 인덱스 재빌드
    print("\n[4단계] 검색 인덱스 재빌드...")
    try:
        conn.execute("INSERT INTO cases_fts(cases_fts) VALUES('rebuild')")
        conn.commit()
        print("  완료")
    except Exception as e:
        print(f"  경고: FTS5 재빌드 실패 ({e}) - LIKE 검색으로 대체됩니다")

    # 최종 통계
    cur = conn.execute("SELECT COUNT(*), SUM(scraped) FROM cases")
    total, scraped = cur.fetchone()
    print(f"\n완료: 전체 {total}건 중 상세 수집 {scraped}건")
    conn.close()


if __name__ == "__main__":
    main()
