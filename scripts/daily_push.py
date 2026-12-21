#!/usr/bin/env python3
"""每日推送：策略状态 + 要闻 + 研报，推到手机。

内容
----
1. 策略状态（本地 QuantDB 最新交易日）
   - 广度（主板非 ST 站上 MA20 占比）、按手册规则给出的 e
   - 国证2000 vs MA200、932365 vs MA200（风格开关）
   - ① 恐慌反弹是否触发（广度<15% 或 跌停>100）
   - ② 个股超跌今日触发几只（≥20 只才开仓，列出市值最小前 5）
2. 财经要闻（东方财富要闻，前 5 条）
3. 研报精选（东方财富研报，近 7 天前 5 篇）
4. 回撤提醒（可选：--nav-file 传你的账户/策略净值 CSV，回撤 >25% / >35% 时置顶告警）

推送渠道（--channel 或环境变量 PUSH_CHANNEL）
----
    serverchan  微信「Server酱」   SERVERCHAN_KEY=sctp123...
    bark        iOS Bark          BARK_KEY=xxxx 或 BARK_URL=https://api.day.app/xxxx
    telegram    Telegram          TG_BOT_TOKEN=... TG_CHAT_ID=...
    dingtalk    钉钉机器人        DINGTALK_WEBHOOK=https://oapi.dingtalk.com/robot/send?access_token=...
    wecom       企业微信机器人    WECOM_WEBHOOK=https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...
    feishu      飞书机器人        FEISHU_WEBHOOK=https://open.feishu.cn/open-apis/bot/v2/hook/...
    email       SMTP              SMTP_HOST/SMTP_PORT/SMTP_USER/SMTP_PASSWORD/MAIL_TO
    stdout      只打印（默认，等同 --dry-run）

用法
----
    python scripts/daily_push.py --dry-run
    python scripts/daily_push.py --channel serverchan --key sctp123...
    python scripts/daily_push.py --channel bark --key xxxx --nav-file ~/nav.csv

定时（交易日 15:40）：
    40 15 * * 1-5 cd /path/QuantMind && python scripts/daily_push.py >> /tmp/daily_push.log 2>&1
"""

from __future__ import annotations

import argparse
import json
import os
import re
import smtplib
import sys
import urllib.parse
import urllib.request
from email.mime.text import MIMEText
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))

import research_dip_reversal as R  # noqa: E402

UA = {"User-Agent": "Mozilla/5.0 (QuantMind daily push)"}


# ---------------------------------------------------------------------------
# 策略状态
# ---------------------------------------------------------------------------
def _http_json(url: str, timeout: int = 12):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def market_state() -> dict:
    """读最近 30 个交易日：广度 / 均线 / 跌停 / ② 信号。"""
    import duckdb

    con = duckdb.connect()
    con.execute("set threads=4")
    days = [
        r[0]
        for r in con.execute(
            f"select distinct time from read_parquet('{R.KLINE}/*/data.parquet') "
            "order by time desc limit 30"
        ).fetchall()
    ]
    days = sorted(days)
    kp = (
        "["
        + ",".join(
            f"'{R.KLINE}/dt={pd.Timestamp(d):%Y%m%d}/data.parquet'" for d in days
        )
        + "]"
    )
    fp = (
        "["
        + ",".join(f"'{R.FEAT}/dt={pd.Timestamp(d):%Y%m%d}/data.parquet'" for d in days)
        + "]"
    )
    d = con.execute(
        f"""
        select k.symbol, k.time, k.open, k.high, k.low, k.close, k.volume, k.amount,
               f.close as adj_close, f.is_st, f.total_mv, f.pct_change
        from read_parquet({kp}) k
        join read_parquet({fp}) f using (symbol, time)
        where regexp_matches(k.symbol, '{R.UNIV_RE}')
        order by k.symbol, k.time
        """
    ).df()
    d["dt"] = pd.to_datetime(d["time"])
    d["fac"] = (d["adj_close"] / d["close"]).fillna(1.0)
    d["a_close"] = d["close"] * d["fac"]
    g = d.groupby("symbol", sort=False)
    d["ri"] = g.cumcount()
    d["ma20"] = g["a_close"].transform(lambda x: x.rolling(20).mean())
    d["ret20"] = g["a_close"].pct_change(20)
    d["drop20"] = d["ret20"].shift(1)
    d["red"] = d["a_close"].pct_change() > 0
    d["first_red"] = d["red"] & (~g["red"].shift(1).fillna(False))
    lim = np.floor(g["close"].shift(1) * 1.1 * 100 + 0.5) / 100
    d["is_lu"] = (d["close"] >= lim - 0.005) | (g["a_close"].pct_change() >= 0.098)
    d["st"] = d["is_st"].fillna(0) > 0
    d["vol_r20"] = d["volume"] / g["volume"].transform(
        lambda x: x.shift(1).rolling(20).mean()
    )

    last = d["dt"].max()
    today = d[d["dt"] == last]
    valid = today["ma20"].notna()
    breadth = float((today.loc[valid, "a_close"] > today.loc[valid, "ma20"]).mean())
    limit_down = int((today["pct_change"] <= -9.8).sum())
    sig = today[
        (today["drop20"] <= -0.20)
        & (~today["st"])
        & (~today["is_lu"])
        & today["first_red"]
        & (today["ri"] >= 25)
        & (today["vol_r20"] >= 2.0)
    ]
    top = sig.sort_values("total_mv").head(5)

    # 指数 / 风格开关
    def _index_state(path: Path) -> tuple[float, float]:
        s = pd.read_parquet(path)
        s.columns = [str(c).lower() for c in s.columns]
        if "date" in s.columns:
            s = s.set_index("date")
        s.index = pd.DatetimeIndex(s.index)
        px = s["close"] if "close" in s.columns else s["c"]
        px = px.astype(float).sort_index()
        return float(px.iloc[-1]), float(px.rolling(200).mean().iloc[-1])

    zz_now, zz_ma = _index_state(R.REPO / "refdata/index_zz2000.parquet")
    fcf_now, fcf_ma = _index_state(R.REPO / "refdata/index_932365.parquet")
    return {
        "date": last,
        "breadth": breadth,
        "limit_down": limit_down,
        "n_sig": int(len(sig)),
        "top": top,
        "zz": (zz_now, zz_ma),
        "fcf": (fcf_now, fcf_ma),
    }


def suggested_e(st: dict, today: pd.Timestamp) -> tuple[float, list[str]]:
    notes = []
    e = 1.0 if st["zz"][0] >= st["zz"][1] else 0.5
    notes.append(f"国证2000 {'≥' if e == 1 else '<'} MA200 → e={e}")
    if st["breadth"] < 0.30:
        e = min(e, 0.3)
        notes.append(f"广度 {st['breadth']:.1%} <30% → e≤0.3")
    if today.month == 1:
        e = min(e, 0.5)
        notes.append("下月 1 月 → e≤0.5")
    if today.month == 4:
        e = min(e, 0.5)
        notes.append("下月 4 月 → e=0")
    if st["fcf"][0] > st["fcf"][1] and st["breadth"] < 0.30:
        e = 0.0
        notes.append("932365 强 且 广度<30% → e=0")
    return e, notes


# ---------------------------------------------------------------------------
# 新闻 / 研报
# ---------------------------------------------------------------------------
def fetch_news(n: int = 5) -> list[dict]:
    url = (
        "https://np-listapi.eastmoney.com/comm/web/getNewsByColumns"
        f"?client=web&biz=web_news_col&column=345&order=1&needInteractData=0"
        f"&page_index=1&page_size={n + 5}&req_trace={int(pd.Timestamp.now().timestamp())}"
    )
    try:
        j = _http_json(url)
        out = []
        for x in j.get("data", {}).get("list", []):
            title = re.sub(r"^【|】.*$", "", x.get("title", "")).strip()
            if title and title not in [o["title"] for o in out]:
                out.append({"title": title, "summary": (x.get("summary") or "")[:80]})
            if len(out) >= n:
                break
        return out
    except Exception as exc:  # noqa: BLE001
        return [{"title": f"（要闻获取失败：{exc}）", "summary": ""}]


def fetch_reports(n: int = 5) -> list[dict]:
    end = pd.Timestamp.now().strftime("%Y-%m-%d")
    begin = (pd.Timestamp.now() - pd.Timedelta(days=7)).strftime("%Y-%m-%d")
    url = (
        "https://reportapi.eastmoney.com/report/list?industryCode=*&pageSize=30"
        f"&pageNo=1&fields=&qType=0&orgCode=&rating=&ratingChange="
        f"&beginTime={begin}&endTime={end}"
    )
    try:
        j = _http_json(url)
        out = []
        for x in j.get("data", []):
            out.append(
                {
                    "title": x.get("title", ""),
                    "stock": x.get("stockName", ""),
                    "org": x.get("orgSName", ""),
                    "date": str(x.get("publishDate", ""))[:10],
                    "code": x.get("infoCode", ""),
                }
            )
            if len(out) >= n:
                break
        return out
    except Exception as exc:  # noqa: BLE001
        return [
            {
                "title": f"（研报获取失败：{exc}）",
                "stock": "",
                "org": "",
                "date": "",
                "code": "",
            }
        ]


# ---------------------------------------------------------------------------
# 文本
# ---------------------------------------------------------------------------
def build_digest(nav_file: str | None = None) -> tuple[str, str]:
    st = market_state()
    e, notes = suggested_e(st, st["date"])
    title = f"QuantMind 日报 {st['date']:%m-%d}｜广度{st['breadth']:.0%} e={e:.1f} ②信号{st['n_sig']}只"

    lines = [f"## {title}", ""]
    if nav_file and Path(nav_file).exists():
        nav = pd.read_csv(nav_file)
        col = "nav" if "nav" in nav.columns else nav.columns[-1]
        s = pd.to_numeric(nav[col], errors="coerce").dropna()
        if len(s) > 1:
            dd = float(s.iloc[-1] / s.cummax().iloc[-1] - 1)
            if dd <= -0.35:
                lines.append(f"🚨 **回撤 {dd:.1%} > 35%：暂停开仓，复盘后再启动**")
            elif dd <= -0.25:
                lines.append(f"⚠️ **回撤 {dd:.1%} > 25%：e 手动乘 0.5 降到半仓**")
            else:
                lines.append(f"账户回撤 {dd:.1%}（阈值：25% 降半仓 / 35% 暂停）")
            lines.append("")

    lines += [
        "### 策略状态",
        f"- 广度 **{st['breadth']:.1%}** · 跌停 {st['limit_down']} 家 · 交易日 {st['date']:%Y-%m-%d}",
        f"- 国证2000 {st['zz'][0]:,.0f} / MA200 {st['zz'][1]:,.0f}",
        f"- 932365 {st['fcf'][0]:,.0f} / MA200 {st['fcf'][1]:,.0f}",
        f"- **e 建议：{e:.1f}**（" + "；".join(notes) + "）",
    ]
    fake_ok = st["breadth"] < 0.15 or st["limit_down"] > 100
    lines.append(
        f"- ① 恐慌反弹：{'**可能触发**（广度<15% 或 跌停>100）' if fake_ok else '未触发'}"
    )
    if st["n_sig"] >= 20:
        lines.append(
            f"- ② 个股超跌：**今日 {st['n_sig']} 只 ≥20，开仓**（按市值取前 5~10 只）"
        )
        for _, r in st["top"].iterrows():
            lines.append(
                f"  - {r['symbol']} {r['total_mv'] / 1e8:.0f}亿 "
                f"跌{r['drop20']:.0%} 量比{r['vol_r20']:.1f}"
            )
    else:
        lines.append(f"- ② 个股超跌：今日 {st['n_sig']} 只（<20，不开仓）")

    lines += ["", "### 财经要闻"]
    for x in fetch_news():
        lines.append(f"- {x['title']}")
    lines += ["", "### 研报精选（近 7 天）"]
    for r in fetch_reports():
        link = (
            f"https://data.eastmoney.com/report/info/{r['code']}.html"
            if r["code"]
            else ""
        )
        lines.append(f"- {r['stock']} {r['title']}（{r['org']} {r['date']}）{link}")
    return title, "\n".join(lines)


# ---------------------------------------------------------------------------
# 推送
# ---------------------------------------------------------------------------
def _post_json(url: str, payload: dict) -> None:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={**UA, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        r.read()


def push(channel: str, key: str, title: str, text: str) -> None:
    if channel == "stdout":
        print(text)
        return
    if channel == "serverchan":
        url = f"https://sctapi.ftqq.com/{key}.send"
        req = urllib.request.Request(
            url,
            data=urllib.parse.urlencode({"title": title, "desp": text}).encode(),
            headers={**UA, "Content-Type": "application/x-www-form-urlencoded"},
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            print(r.read().decode()[:200])
    elif channel == "bark":
        url = key if key.startswith("http") else f"https://api.day.app/{key}"
        _post_json(
            url.rstrip("/") + "/push",
            {"title": title, "body": text[:3000], "group": "quantmind"},
        )
    elif channel == "telegram":
        token, chat = (
            key.split(":")
            if ":" in key
            else (os.getenv("TG_BOT_TOKEN"), os.getenv("TG_CHAT_ID"))
        )
        _post_json(
            f"https://api.telegram.org/bot{token}/sendMessage",
            {"chat_id": chat, "text": text[:4000]},
        )
    elif channel == "dingtalk":
        _post_json(
            os.getenv("DINGTALK_WEBHOOK", key),
            {"msgtype": "markdown", "markdown": {"title": title, "text": text[:4000]}},
        )
    elif channel == "wecom":
        _post_json(
            os.getenv("WECOM_WEBHOOK", key),
            {"msgtype": "markdown", "markdown": {"content": text[:4000]}},
        )
    elif channel == "feishu":
        _post_json(
            os.getenv("FEISHU_WEBHOOK", key),
            {"msg_type": "text", "content": {"text": f"{title}\n\n{text}"[:4000]}},
        )
    elif channel == "gotify":
        # key 格式：http://host:8081|TOKEN（或设 GOTIFY_URL 环境变量 + 只传 TOKEN）
        url, tok = (
            key.split("|", 1) if "|" in key else (os.getenv("GOTIFY_URL", ""), key)
        )
        if not url:
            raise SystemExit("gotify 需要 key 形如 http://host:8081|TOKEN")
        _post_json(
            f"{url.rstrip('/')}/message?token={urllib.parse.quote(tok)}",
            {"title": title, "message": text, "priority": 5},
        )
    elif channel == "email":
        host, port = os.getenv("SMTP_HOST", ""), int(os.getenv("SMTP_PORT", "465"))
        user, pwd = os.getenv("SMTP_USER", ""), os.getenv("SMTP_PASSWORD", "")
        to = os.getenv("MAIL_TO", user)
        msg = MIMEText(text, "plain", "utf-8")
        msg["Subject"] = title
        msg["From"], msg["To"] = user, to
        with smtplib.SMTP_SSL(host, port) as srv:
            srv.login(user, pwd)
            srv.sendmail(user, [to], msg.as_string())
    else:
        raise SystemExit(f"未知渠道 {channel}")
    print(f"[push] {channel} → {title}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", default=os.getenv("PUSH_CHANNEL", "stdout"))
    ap.add_argument("--key", default="")
    ap.add_argument("--nav-file", default="", help="账户/策略净值 CSV（日期, nav）")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    title, text = build_digest(args.nav_file or None)
    if args.dry_run or args.channel == "stdout":
        print(text)
        return
    push(args.channel, args.key, title, text)


if __name__ == "__main__":
    main()
