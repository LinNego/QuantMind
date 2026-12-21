#!/usr/bin/env python3
"""每日财经早报：要闻 + 7x24 快讯 + 研报 + 今日事件标签。

产物
----
1. 静态全文页  /var/www/html/daily/YYYYMMDD.html  →  http://<ip>/daily/YYYYMMDD.html
2. Gotify 短通知（3 条头条 + 全文链接）

数据源（全部免登录）
--------------------
    要闻    np-listapi.eastmoney.com（column=345，2 页 × 50）
    快讯    RSSHub /cls/depth（财联社，约 40 条）
    研报    reportapi.eastmoney.com（近 7 天）
    标签    /root/rss-stack/eventdb/events.sqlite（当日事件标签统计）

用法
----
    python3 daily_news_push.py --dry-run
    python3 daily_news_push.py --gotify http://127.0.0.1:8081 --token ARfVo70FIKO.A.C
    python3 daily_news_push.py --serverchan <SENDKEY>

定时（交易日 08:30）
    30 8 * * 1-5 /usr/bin/python3 /root/rss-stack/daily_news_push.py --gotify http://127.0.0.1:8081 --token ARfVo70FIKO.A.C >> /var/log/daily_news.log 2>&1
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import re
import sqlite3
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

UA = {"User-Agent": "Mozilla/5.0 (QuantMind daily news)"}
RSSHUB = "http://127.0.0.1:1200"
EVENT_DB = Path("/root/rss-stack/eventdb/events.sqlite")
PAGE_DIR = Path("/var/www/html/daily")
PUBLIC_BASE = "http://120.77.253.177"
TZ = dt.timezone(dt.timedelta(hours=8))


def http_bytes(url: str, timeout: int = 15) -> bytes:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def http_json(url: str, timeout: int = 15):
    return json.loads(http_bytes(url, timeout).decode("utf-8", "ignore"))


def clean(s: str) -> str:
    s = re.sub(r"<[^>]+>", " ", s or "")
    return html.unescape(re.sub(r"\s+", " ", s)).strip()


def parse_dt(s: str) -> dt.datetime | None:
    s = (s or "").strip()
    for fmt in ("%a, %d %b %Y %H:%M:%S %z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            d = dt.datetime.strptime(s, fmt)
            if d.tzinfo is None:
                d = d.replace(tzinfo=TZ)
            return d.astimezone(TZ)
        except ValueError:
            continue
    return None


# ---------------------------------------------------------------------------
def fetch_news(n: int = 20) -> list[dict]:
    out, seen = [], set()
    for page in (1, 2):
        url = (
            "https://np-listapi.eastmoney.com/comm/web/getNewsByColumns"
            f"?client=web&biz=web_news_col&column=345&order=1&needInteractData=0"
            f"&page_index={page}&page_size=50&req_trace={int(dt.datetime.now().timestamp())}"
        )
        try:
            j = http_json(url)
        except Exception as exc:  # noqa: BLE001
            if not out:
                out.append(
                    {
                        "title": f"（要闻获取失败：{exc}）",
                        "summary": "",
                        "url": "",
                        "media": "",
                    }
                )
            break
        for x in j.get("data", {}).get("list", []):
            t = re.sub(r"^【|】.*$", "", x.get("title", "")).strip()
            if t and t not in seen:
                seen.add(t)
                out.append(
                    {
                        "title": t,
                        "summary": clean(x.get("summary", ""))[:140],
                        "url": x.get("uniqueUrl") or x.get("url", ""),
                        "media": x.get("mediaName", ""),
                    }
                )
            if len(out) >= n:
                break
        if len(out) >= n:
            break
    return out


def fetch_cls(n: int = 50) -> list[dict]:
    try:
        root = ET.fromstring(http_bytes(f"{RSSHUB}/cls/depth"))
    except Exception as exc:  # noqa: BLE001
        return [
            {"title": f"（快讯获取失败：{exc}）", "summary": "", "url": "", "time": ""}
        ]
    out = []
    for it in list(root.iter("item"))[:n]:
        d = parse_dt((it.findtext("pubDate") or "").strip())
        out.append(
            {
                "title": clean((it.findtext("title") or "").strip()),
                "summary": clean((it.findtext("description") or "").strip())[:150],
                "url": (it.findtext("link") or "").strip(),
                "time": d.strftime("%H:%M") if d else "",
            }
        )
    return out


def fetch_reports(n: int = 20) -> list[dict]:
    end = dt.date.today().strftime("%Y-%m-%d")
    begin = (dt.date.today() - dt.timedelta(days=7)).strftime("%Y-%m-%d")
    url = (
        "https://reportapi.eastmoney.com/report/list?industryCode=*&pageSize=50"
        f"&pageNo=1&fields=&qType=0&orgCode=&rating=&ratingChange="
        f"&beginTime={begin}&endTime={end}"
    )
    try:
        j = http_json(url)
        out = []
        for x in j.get("data", []) or []:
            code = x.get("infoCode", "")
            out.append(
                {
                    "stock": x.get("stockName", ""),
                    "title": x.get("title", ""),
                    "org": x.get("orgSName", ""),
                    "date": str(x.get("publishDate", ""))[:10],
                    "url": f"https://data.eastmoney.com/report/info/{code}.html"
                    if code
                    else "",
                }
            )
            if len(out) >= n:
                break
        return out
    except Exception as exc:  # noqa: BLE001
        return [
            {
                "stock": "",
                "title": f"（研报获取失败：{exc}）",
                "org": "",
                "date": "",
                "url": "",
            }
        ]


def today_tags() -> list[tuple[str, int]]:
    """当日事件标签统计（来自本地事件库）。"""
    if not EVENT_DB.exists():
        return []
    day = dt.date.today().strftime("%Y%m%d")
    try:
        con = sqlite3.connect(f"file:{EVENT_DB}?mode=ro", uri=True)
        rows = con.execute(
            "select tags from events where date=? and tags != ''", (day,)
        ).fetchall()
        con.close()
    except Exception:  # noqa: BLE001
        return []
    cnt: dict[str, int] = {}
    for (tags,) in rows:
        for t in tags.split(","):
            cnt[t] = cnt.get(t, 0) + 1
    return sorted(cnt.items(), key=lambda x: -x[1])[:8]


# ---------------------------------------------------------------------------
def build() -> tuple[str, str, str]:
    today = dt.date.today()
    news = fetch_news()
    telegraph = fetch_cls()
    reports = fetch_reports()
    tags = today_tags()
    title = f"QuantMind 早报 {today:%m-%d}"
    body = "\n".join(
        [f"· {x['title'][:34]}" for x in news[:3]]
        + [
            "",
            f"全文（{len(news)} 要闻 · {len(telegraph)} 快讯 · {len(reports)} 研报）：",
            f"{PUBLIC_BASE}/daily/{today:%Y%m%d}.html",
        ]
    )
    parts = [
        "<!doctype html><meta charset='utf-8'>",
        f"<title>QuantMind 早报 {today:%Y-%m-%d}</title>",
        "<style>body{font:15px/1.6 -apple-system,'PingFang SC',sans-serif;"
        "max-width:760px;margin:24px auto;padding:0 16px;color:#222}"
        "h2{margin:26px 0 8px;font-size:18px;border-left:4px solid #1a73e8;padding-left:8px}"
        "li{margin:10px 0}.s{color:#666;font-size:13px}"
        "a{color:#1a73e8;text-decoration:none}.t{font-weight:600}"
        ".m{color:#999;font-size:12px}.tags span{display:inline-block;background:#eef3fb;"
        "color:#345;border-radius:10px;padding:2px 10px;margin:3px 4px 0 0;font-size:13px}</style>",
        f"<h1>QuantMind 早报 {today:%Y-%m-%d}</h1>",
    ]
    if tags:
        parts.append(
            "<div class='tags'>"
            + "".join(f"<span>{t} ×{n}</span>" for t, n in tags)
            + "</div>"
        )
    parts.append("<h2>财经要闻</h2><ul>")
    for x in news:
        parts.append(
            f"<li><a class='t' href='{x['url']}' target='_blank'>{x['title']}</a>"
            f"<div class='s'>{x['summary']}</div></li>"
        )
    parts.append("</ul><h2>7×24 快讯</h2><ul>")
    for x in telegraph:
        parts.append(
            f"<li><span class='m'>{x['time']}</span> "
            f"<a href='{x['url']}' target='_blank'>{x['title']}</a>"
            f"<div class='s'>{x['summary']}</div></li>"
        )
    parts.append("</ul><h2>研报精选（近 7 天）</h2><ul>")
    for r in reports:
        parts.append(
            f"<li><a href='{r['url']}' target='_blank'>{r['stock']} {r['title']}</a>"
            f"<div class='s'>{r['org']} · {r['date']}</div></li>"
        )
    parts.append("</ul>")
    return title, body, "\n".join(parts)


def write_page(html_text: str) -> str:
    day = f"{dt.date.today():%Y%m%d}"
    PAGE_DIR.mkdir(parents=True, exist_ok=True)
    path = PAGE_DIR / f"{day}.html"
    path.write_text(html_text, encoding="utf-8")
    return str(path)


def push_gotify(url: str, token: str, title: str, text: str) -> None:
    data = json.dumps({"title": title, "message": text, "priority": 5}).encode()
    req = urllib.request.Request(
        f"{url.rstrip('/')}/message?token={urllib.parse.quote(token)}",
        data=data,
        headers={**UA, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        r.read()


def push_serverchan(key: str, title: str, text: str) -> None:
    req = urllib.request.Request(
        f"https://sctapi.ftqq.com/{key}.send",
        data=urllib.parse.urlencode({"title": title, "desp": text}).encode(),
        headers={**UA, "Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        r.read()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--gotify", default="")
    ap.add_argument("--token", default="")
    ap.add_argument("--serverchan", default="")
    args = ap.parse_args()
    title, text, page = build()
    print(f"[page] {write_page(page)}")
    if args.dry_run or (not args.gotify and not args.serverchan):
        print(text)
        return
    if args.gotify and args.token:
        push_gotify(args.gotify, args.token, title, text)
        print(f"[push] gotify → {title}")
    if args.serverchan:
        push_serverchan(args.serverchan, title, text)
        print(f"[push] serverchan → {title}")


if __name__ == "__main__":
    sys.exit(main())
