#!/usr/bin/env python3
"""自建事件库：从公网 RSS / 公开接口抓「新闻 + 研报 → 事件」，落 SQLite。

数据源（全部免登录）
--------------------
    cls        财联社要闻       RSSHub  /cls/depth
    sina       新浪财经国内     RSSHub  /sina/finance
    em_news    东方财富要闻      np-listapi.eastmoney.com（分页）
    em_report  东方财富研报      reportapi.eastmoney.com（近 7 天）

事件库表结构（events）
----------------------
    hash       sha1(source+url 或 title)，去重用
    ts         发布时间（Asia/Shanghai，ISO）
    date       YYYYMMDD
    source     cls / sina / em_news / em_report
    kind       telegraph / news / report
    title / summary / url
    tickers    文中提到的 A 股代码，逗号分隔（代码 + 股票名匹配）
    tags       事件标签，逗号分隔（业绩预告/回购/增持/减持/解禁/立案/监管/中标…）
    direction  bullish / bearish / neutral
    fetched_at 入库时间

用法
----
    python event_db.py                 # 抓一轮入库
    python event_db.py --stats         # 看库里的统计
    python event_db.py --refresh-names # 刷新股票名称表

定时（每 30 分钟）
    */30 * * * * python3 /root/rss-stack/event_db.py >> /var/log/event_db.log 2>&1
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sqlite3
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

TZ = timezone(timedelta(hours=8))
ROOT = Path(os.environ.get("EVENTDB_DIR", "/root/rss-stack/eventdb"))
DB = ROOT / "events.sqlite"
NAMES_FILE = ROOT / "stock_names.json"
RSSHUB = os.environ.get("RSSHUB_BASE_URL", "http://127.0.0.1:1200").rstrip("/")
UA = {"User-Agent": "Mozilla/5.0 (QuantMind eventdb)"}

# 事件关键词 → (标签, 方向)。顺序即优先级。
RULES = (
    # 利空先判
    ("立案", "立案调查", "bearish"),
    ("退市", "退市风险", "bearish"),
    ("警示函", "监管", "bearish"),
    ("处罚", "监管", "bearish"),
    ("违规", "监管", "bearish"),
    ("问询函", "监管", "bearish"),
    ("减持", "减持", "bearish"),
    ("解禁", "解禁", "bearish"),
    ("预亏", "业绩预亏", "bearish"),
    ("亏损", "业绩预亏", "bearish"),
    ("商誉减值", "商誉减值", "bearish"),
    ("停牌", "停牌", "bearish"),
    # 利好
    ("业绩预告", "业绩预告", "bullish"),
    ("业绩快报", "业绩快报", "bullish"),
    ("预增", "业绩预增", "bullish"),
    ("预盈", "业绩预增", "bullish"),
    ("扭亏", "扭亏为盈", "bullish"),
    ("净利润增长", "业绩预增", "bullish"),
    ("回购", "回购", "bullish"),
    ("增持", "增持", "bullish"),
    ("举牌", "举牌", "bullish"),
    ("中标", "中标", "bullish"),
    ("重大合同", "重大合同", "bullish"),
    ("签订", "重大合同", "bullish"),
    ("战略合作", "战略合作", "bullish"),
    ("分红", "分红", "bullish"),
    ("高送转", "高送转", "bullish"),
    ("股权激励", "股权激励", "bullish"),
    ("员工持股", "员工持股", "bullish"),
    ("海外", "出海", "neutral"),
    ("重组", "重组", "bullish"),
    ("并购", "重组", "bullish"),
    ("收购", "重组", "bullish"),
    ("复牌", "复牌", "bullish"),
    ("摘帽", "摘帽", "bullish"),
    # 中性/宏观
    ("降准", "货币", "neutral"),
    ("降息", "货币", "neutral"),
    ("LPR", "货币", "neutral"),
    ("国常会", "政策", "neutral"),
    ("政策", "政策", "neutral"),
    ("涨停", "涨停", "neutral"),
    ("连板", "涨停", "neutral"),
)
_CODE_RE = re.compile(r"(?<!\d)((?:60|00|30|68|8[3-9]|43|92)\d{4})(?!\d)")


# ---------------------------------------------------------------------------
def http_get(url: str, timeout: int = 15) -> bytes:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def parse_dt(s: str) -> datetime | None:
    s = (s or "").strip()
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%a, %d %b %Y %H:%M:%S %z",
        "%a, %d %b %Y %H:%M:%S %Z",
    ):
        try:
            d = datetime.strptime(s, fmt)
            if d.tzinfo is None:
                d = d.replace(tzinfo=TZ)
            return d.astimezone(TZ)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(s).astimezone(TZ)
    except Exception:  # noqa: BLE001
        return None


def clean_html(s: str) -> str:
    s = re.sub(r"<[^>]+>", " ", s or "")
    return html.unescape(re.sub(r"\s+", " ", s)).strip()


def parse_rss(data: bytes) -> list[dict]:
    out = []
    root = ET.fromstring(data)
    for it in root.iter("item"):
        d = parse_dt((it.findtext("pubDate") or "").strip()) or parse_dt(
            (it.findtext("published") or "").strip()
        )
        out.append(
            {
                "title": clean_html((it.findtext("title") or "").strip()),
                "summary": clean_html((it.findtext("description") or "").strip())[:500],
                "url": (it.findtext("link") or "").strip(),
                "ts": (d or datetime.now(TZ)).isoformat(),
            }
        )
    return out


# ---------------------------------------------------------------------------
def fetch_cls() -> list[dict]:
    items = parse_rss(http_get(f"{RSSHUB}/cls/depth"))
    for x in items:
        x.update(source="cls", kind="telegraph")
    return items


def fetch_sina() -> list[dict]:
    items = parse_rss(http_get(f"{RSSHUB}/sina/finance"))
    for x in items:
        x.update(source="sina", kind="news")
    return items


def fetch_em_news(pages: int = 3) -> list[dict]:
    out = []
    for page in range(1, pages + 1):
        url = (
            "https://np-listapi.eastmoney.com/comm/web/getNewsByColumns"
            f"?client=web&biz=web_news_col&column=345&order=1&needInteractData=0"
            f"&page_index={page}&page_size=50&req_trace={int(time.time())}"
        )
        j = json.loads(http_get(url))
        for x in j.get("data", {}).get("list", []):
            out.append(
                {
                    "title": clean_html(x.get("title", "")),
                    "summary": clean_html(x.get("summary", ""))[:500],
                    "url": x.get("uniqueUrl") or x.get("url", ""),
                    "ts": (
                        parse_dt(x.get("showTime", "")) or datetime.now(TZ)
                    ).isoformat(),
                    "source": "em_news",
                    "kind": "news",
                }
            )
    return out


def fetch_em_reports(days: int = 7) -> list[dict]:
    end = datetime.now(TZ).date().isoformat()
    begin = (datetime.now(TZ).date() - timedelta(days=days)).isoformat()
    url = (
        "https://reportapi.eastmoney.com/report/list?industryCode=*&pageSize=100"
        f"&pageNo=1&fields=&qType=0&orgCode=&rating=&ratingChange="
        f"&beginTime={begin}&endTime={end}"
    )
    j = json.loads(http_get(url))
    out = []
    for x in j.get("data", []) or []:
        title = f"{x.get('stockName', '')} {x.get('title', '')}".strip()
        out.append(
            {
                "title": title,
                "summary": f"{x.get('orgSName', '')} {str(x.get('publishDate', ''))[:10]}",
                "url": f"https://data.eastmoney.com/report/info/{x.get('infoCode', '')}.html",
                "ts": (
                    parse_dt(str(x.get("publishDate", ""))[:10]) or datetime.now(TZ)
                ).isoformat(),
                "source": "em_report",
                "kind": "report",
            }
        )
    return out


# ---------------------------------------------------------------------------
def load_names(refresh: bool = False) -> dict[str, str]:
    """股票名 → 代码（缓存在 stock_names.json，超过 7 天自动刷新）。"""
    if NAMES_FILE.exists() and not refresh:
        age = time.time() - NAMES_FILE.stat().st_mtime
        if age < 7 * 86400:
            return json.loads(NAMES_FILE.read_text())
    url = (
        "https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=6000&po=1&np=1"
        "&fltt=2&invt=2&fid=f3&fs=m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23&fields=f12,f14"
    )
    existing = json.loads(NAMES_FILE.read_text()) if NAMES_FILE.exists() else {}
    try:
        j = json.loads(http_get(url))
    except Exception:  # noqa: BLE001 接口被墙/断连时用旧表
        return existing
    names = {}
    for x in j.get("data", {}).get("diff", []) or []:
        code, name = str(x.get("f12", "")), str(x.get("f14", "")).strip()
        if code and name and len(name) >= 2:
            names[name] = code
    if names:
        ROOT.mkdir(parents=True, exist_ok=True)
        NAMES_FILE.write_text(json.dumps(names, ensure_ascii=False))
        return names
    return existing


def tag_text(text: str) -> tuple[str, str]:
    tags, dirs = [], []
    for kw, tag, direction in RULES:
        if kw in text:
            if tag not in tags:
                tags.append(tag)
                dirs.append(direction)
            if len(tags) >= 3:
                break
    d = (
        "bullish"
        if "bullish" in dirs
        else ("bearish" if "bearish" in dirs else "neutral")
    )
    return ",".join(tags), d


def extract_tickers(text: str, names: dict[str, str]) -> str:
    codes = set(_CODE_RE.findall(text))
    for name, code in names.items():
        if name in text:
            codes.add(code)
    return ",".join(sorted(codes)[:5])


# ---------------------------------------------------------------------------
def init_db(con: sqlite3.Connection) -> None:
    con.executescript(
        """
        create table if not exists events (
            hash text primary key,
            ts text, date text, source text, kind text,
            title text, summary text, url text,
            tickers text, tags text, direction text,
            fetched_at text
        );
        create index if not exists idx_events_date on events(date);
        create index if not exists idx_events_source on events(source);
        """
    )


def run() -> None:
    ROOT.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB)
    init_db(con)
    names = load_names()
    rows, errors = [], []
    for name, fn in (
        ("cls", fetch_cls),
        ("sina", fetch_sina),
        ("em_news", fetch_em_news),
        ("em_report", fetch_em_reports),
    ):
        try:
            rows += fn()
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{name}: {exc}")
    now = datetime.now(TZ).isoformat()
    n_new = 0
    for x in rows:
        text = f"{x['title']} {x['summary']}"
        tags, direction = tag_text(text)
        tickers = extract_tickers(text, names)
        h = hashlib.sha1(f"{x['source']}|{x['url'] or x['title']}".encode()).hexdigest()
        cur = con.execute(
            "insert or ignore into events (hash, ts, date, source, kind, title, summary,"
            " url, tickers, tags, direction, fetched_at) values (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                h,
                x["ts"],
                x["ts"][:10].replace("-", ""),
                x["source"],
                x["kind"],
                x["title"],
                x["summary"],
                x["url"],
                tickers,
                tags,
                direction,
                now,
            ),
        )
        n_new += cur.rowcount
    con.commit()
    con.close()
    print(f"[eventdb] fetched {len(rows)} · new {n_new} · errors {len(errors)}")
    for e in errors:
        print("  !", e)


def stats() -> None:
    if not DB.exists():
        print("库还不存在")
        return
    con = sqlite3.connect(DB)
    total = con.execute("select count(*) from events").fetchone()[0]
    print(f"总事件 {total} · {DB}")
    print("\n按来源：")
    for s, n in con.execute(
        "select source, count(*) from events group by source order by 2 desc"
    ):
        print(f"  {s:<10} {n}")
    print("\n按日期（最近 10 天）：")
    for d, n in con.execute(
        "select date, count(*) from events group by date order by 1 desc limit 10"
    ):
        print(f"  {d} {n}")
    print("\n事件标签 Top 15：")
    for tag, n in con.execute(
        "select tags, count(*) from events where tags != '' group by tags order by 2 desc limit 15"
    ):
        print(f"  {tag:<30} {n}")
    print(
        "\n带股票代码的事件数：",
        con.execute("select count(*) from events where tickers != ''").fetchone()[0],
    )
    con.close()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--refresh-names", action="store_true")
    args = ap.parse_args()
    if args.stats:
        stats()
        return
    if args.refresh_names:
        load_names(refresh=True)
        print("names refreshed")
        return
    run()


if __name__ == "__main__":
    sys.exit(main())
