#!/usr/bin/env python3
"""
공공데이터 활용사례 뷰어
Usage: python app.py [--port 5000] [--db data.db]
"""

import sqlite3
import os
import re
import json
import argparse
from html import unescape
from flask import Flask, render_template, request, jsonify, Response, abort

DB_PATH = os.path.join(os.path.dirname(__file__), "data", "data.db")

app = Flask(__name__)

_db = None


def get_db():
    global _db
    if _db is None:
        _db = sqlite3.connect(
            app.config["DB_PATH"], check_same_thread=False
        )
        _db.row_factory = sqlite3.Row
        _db.execute("PRAGMA journal_mode=WAL")
        _db.execute("PRAGMA query_only=1")  # 뷰어는 읽기 전용
    return _db


# ──────────────────────────────────────────────
# API 엔드포인트
# ──────────────────────────────────────────────

@app.route("/api/stats")
def api_stats():
    db = get_db()
    row = db.execute(
        "SELECT COUNT(*) as total, SUM(scraped) as scraped, "
        "COUNT(DISTINCT category) as categories FROM cases"
    ).fetchone()
    return jsonify(dict(row))


@app.route("/api/categories")
def api_categories():
    db = get_db()
    rows = db.execute(
        "SELECT category, COUNT(*) as cnt FROM cases "
        "WHERE category != '' GROUP BY category ORDER BY cnt DESC"
    ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/cases")
def api_cases():
    q = request.args.get("q", "").strip()
    category = request.args.get("category", "").strip()
    scraped_only = request.args.get("scraped_only", "0") == "1"
    sort = request.args.get("sort", "reg_date")  # reg_date | title
    order = request.args.get("order", "desc").upper()
    page = max(1, int(request.args.get("page", 1)))
    limit = min(48, max(12, int(request.args.get("limit", 24))))
    offset = (page - 1) * limit

    db = get_db()

    if order not in ("ASC", "DESC"):
        order = "DESC"
    if sort not in ("reg_date", "title", "category"):
        sort = "reg_date"

    params = []
    where_clauses = []

    if q:
        # FTS5 시도 → 결과 있으면 사용, 없거나 실패 시 LIKE fallback
        fts_ok = False
        try:
            fts_rows = db.execute(
                "SELECT sn FROM cases_fts WHERE cases_fts MATCH ? LIMIT 5000",
                (q,)
            ).fetchall()
            sns = [r["sn"] for r in fts_rows]
            if sns:
                placeholders = ",".join("?" * len(sns))
                where_clauses.append(f"c.sn IN ({placeholders})")
                params.extend(sns)
                fts_ok = True
        except Exception:
            pass

        if not fts_ok:
            like = f"%{q}%"
            where_clauses.append(
                "(c.title LIKE ? OR c.summary LIKE ? OR c.detail_text LIKE ?)"
            )
            params.extend([like, like, like])

    if category:
        where_clauses.append("c.category = ?")
        params.append(category)

    if scraped_only:
        where_clauses.append("c.scraped = 1")

    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    count_row = db.execute(
        f"SELECT COUNT(*) FROM cases c {where_sql}", params
    ).fetchone()
    total = count_row[0]

    rows = db.execute(
        f"""SELECT sn, title, category, svc_type, summary, reg_date,
                   thumb_url,
                   CASE WHEN thumb_data IS NOT NULL THEN 1 ELSE 0 END AS has_thumb,
                   scraped
            FROM cases c {where_sql}
            ORDER BY c.{sort} {order}
            LIMIT ? OFFSET ?""",
        params + [limit, offset],
    ).fetchall()

    items = []
    for r in rows:
        d = dict(r)
        if d["has_thumb"]:
            d["thumb"] = f"/img/thumb/{d['sn']}"
        elif d["thumb_url"]:
            d["thumb"] = d["thumb_url"]
        else:
            d["thumb"] = ""
        del d["thumb_url"]
        del d["has_thumb"]
        items.append(d)

    return jsonify({
        "total": total,
        "page": page,
        "pages": (total + limit - 1) // limit,
        "items": items,
    })


@app.route("/api/case/<sn>")
def api_case(sn):
    db = get_db()
    row = db.execute(
        "SELECT sn, title, category, svc_type, summary, reg_date, "
        "thumb_url, detail_html, detail_text, scraped FROM cases WHERE sn=?",
        (sn,),
    ).fetchone()
    if row is None:
        abort(404)

    d = dict(row)

    # 상세 이미지 목록
    imgs = db.execute(
        "SELECT id, url, CASE WHEN data IS NOT NULL THEN 1 ELSE 0 END AS has_data "
        "FROM detail_images WHERE sn=?",
        (sn,),
    ).fetchall()
    d["images"] = []
    for img in imgs:
        if img["has_data"]:
            d["images"].append(f"/img/detail/{img['id']}")
        else:
            d["images"].append(img["url"])

    # 썸네일
    if db.execute("SELECT 1 FROM cases WHERE sn=? AND thumb_data IS NOT NULL", (sn,)).fetchone():
        d["thumb"] = f"/img/thumb/{sn}"
    elif d["thumb_url"]:
        d["thumb"] = d["thumb_url"]
    else:
        d["thumb"] = ""
    del d["thumb_url"]

    # detail_html 정제
    if d["detail_html"]:
        d["detail_html"] = re.sub(r"<script[^>]*>.*?</script>", "", d["detail_html"], flags=re.DOTALL | re.IGNORECASE)
        d["detail_html"] = re.sub(r"<style[^>]*>.*?</style>", "", d["detail_html"], flags=re.DOTALL | re.IGNORECASE)
        d["detail_html"] = re.sub(r'<a\s', '<a target="_blank" rel="noopener" ', d["detail_html"], flags=re.IGNORECASE)

        # fileDownload.do 이미지 URL → 로컬 DB URL로 교체
        # DB에 없는 이미지(외부 URL)는 숨김 처리하여 alt 텍스트 노출 방지
        img_rows = db.execute(
            "SELECT id, url FROM detail_images WHERE sn=?", (sn,)
        ).fetchall()
        img_map = {row["url"]: f"/img/detail/{row['id']}" for row in img_rows}

        def replace_img_src(m):
            raw = m.group(1)
            full = "https://www.data.go.kr" + unescape(raw) if raw.startswith("/") else unescape(raw)
            if full in img_map:
                return f'src="{img_map[full]}"'
            return 'src="" style="display:none" alt=""'

        d["detail_html"] = re.sub(
            r'src="((?:/cmm/|https?://www\.data\.go\.kr/cmm/)[^"]*)"',
            replace_img_src,
            d["detail_html"],
        )

    return jsonify(d)


# ──────────────────────────────────────────────
# 이미지 서빙
# ──────────────────────────────────────────────

@app.route("/img/thumb/<sn>")
def img_thumb(sn):
    db = get_db()
    row = db.execute("SELECT thumb_data FROM cases WHERE sn=?", (sn,)).fetchone()
    if row and row["thumb_data"]:
        return Response(row["thumb_data"], mimetype="image/jpeg",
                        headers={"Cache-Control": "public, max-age=86400"})
    abort(404)


@app.route("/img/detail/<int:img_id>")
def img_detail(img_id):
    db = get_db()
    row = db.execute("SELECT data FROM detail_images WHERE id=?", (img_id,)).fetchone()
    if row and row["data"]:
        return Response(row["data"], mimetype="image/jpeg",
                        headers={"Cache-Control": "public, max-age=86400"})
    abort(404)


# ──────────────────────────────────────────────
# 메인 페이지
# ──────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")


# ──────────────────────────────────────────────
# 엔트리포인트
# ──────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=5000)
    parser.add_argument("--db", default=DB_PATH)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()

    app.config["DB_PATH"] = args.db
    print(f"뷰어 시작: http://{args.host}:{args.port}")
    app.run(host=args.host, port=args.port, debug=False)
