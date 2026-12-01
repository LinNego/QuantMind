#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""定投回测：固定月投 / 回撤加码 / 止盈阶梯，以及滚动窗口 IRR。

用法:
    python scripts/dca_backtest.py

依赖 data/ 下的 csv（先跑 fetch_data.py）。
IRR 为资金加权（XIRR），非简单收益率。回测阈值为样本内校准，仅作机制演示。
"""
from __future__ import annotations

from pathlib import Path

import pandas as pd
from scipy.optimize import brentq

BASE = Path(__file__).resolve().parents[1]
DATA = BASE / "data"
FILES = [("etf513050", "中概互联513050"), ("hstech", "恒生科技")]

LADDER = [(0.30, 1 / 3), (0.50, 0.5), (0.70, 1.0)]  # 浮盈 30/50/70% 分批止盈


def load(fn: str) -> pd.Series:
    s = pd.read_csv(DATA / f"{fn}.csv", parse_dates=["date"], index_col="date")["close"]
    return s[~s.index.duplicated()].sort_index()


def xirr(flows):
    t0 = flows[0][0]

    def npv(r):
        return sum(cf / (1 + r) ** ((d - t0).days / 365.25) for d, cf in flows)

    try:
        return brentq(npv, -0.999, 10)
    except Exception:
        return float("nan")


def buy_dates(s: pd.Series, start=None):
    start = start or s.index[0]
    months = pd.date_range(start.replace(day=1), s.index[-1], freq="MS")
    out = []
    for m in months:
        idx = s.index[s.index >= m]
        if len(idx):
            out.append(idx[0])
    return out


def amount(mode: str, base: float, dd: float, px: float, ma) -> float:
    if mode == "fixed":
        return base
    if mode == "dd":  # 1 / 1.5 / 2 / 3 倍
        return base * (1 if dd > -0.20 else 1.5 if dd > -0.35 else 2.0 if dd > -0.50 else 3.0)
    if mode == "dd4":  # 1 / 1.5 / 2.5 / 4 倍（本方案使用的档位）
        return base * (1 if dd > -0.25 else 1.5 if dd > -0.40 else 2.5 if dd > -0.55 else 4.0)
    if mode == "ma":
        return base * (1.0 if pd.isna(ma) or px >= ma else 1.5 if px >= 0.85 * ma else 2.5)
    raise ValueError(mode)


def run(s: pd.Series, start=None, n=None, base=1000.0, mode="fixed",
        tp_ladder=None, end=None):
    bd = buy_dates(s, start)
    if n:
        bd = bd[:n]
    if not bd:
        return None
    end = end or s.index[-1]
    ath, ma200 = s.cummax(), s.rolling(200).mean()
    units = cost = realized = 0.0
    flows = []
    for d in bd:
        px = s[d]
        pnl = units * px / cost - 1 if cost > 0 else 0.0
        if tp_ladder:
            for lvl, frac in tp_ladder:
                if cost > 0 and pnl >= lvl:
                    sell = units * frac
                    flows.append((d, sell * px))
                    realized += sell * px
                    units -= sell
                    cost -= cost * frac
                    pnl = units * px / cost - 1 if cost > 0 else 0.0
        amt = amount(mode, base, px / ath[d] - 1, px, ma200[d])
        flows.append((d, -amt))
        units += amt / px
        cost += amt
    val = units * s[end]
    flows.append((end, val))
    invested = -sum(cf for _, cf in flows if cf < 0)
    return dict(invested=invested, value=val + realized,
                mult=(val + realized) / invested, irr=xirr(flows))


def rolling(s: pd.Series, months=36):
    bd = buy_dates(s)
    out = []
    for i in range(0, len(bd) - months):
        r = run(s, start=bd[i], n=months, end=bd[min(i + months, len(bd) - 1)])
        if r:
            out.append(r["irr"])
    return pd.Series(out).dropna()


def main() -> None:
    for fn, name in FILES:
        s = load(fn)
        print(f"\n===== {name}  {s.index[0].date()} ~ {s.index[-1].date()}")
        cases = [
            ("固定月投", dict(mode="fixed")),
            ("回撤加码", dict(mode="dd")),
            ("回撤加码·强", dict(mode="dd4")),
            ("均线加码", dict(mode="ma")),
            ("dd4+50%清仓", dict(mode="dd4", tp_ladder=[(0.5, 1.0)])),
            ("dd4+30/50/70阶梯", dict(mode="dd4", tp_ladder=LADDER)),
        ]
        for label, kw in cases:
            r = run(s, **kw)
            print(f"  {label:18s} 投入{r['invested']/1e4:6.1f}万 期末{r['value']/1e4:7.1f}万 "
                  f"倍数{r['mult']:4.2f} IRR {r['irr']*100:6.1f}%")
        for m in (36, 60):
            x = rolling(s, months=m)
            print(f"  滚动{m}期(n={len(x)}): IRR 中位{x.median()*100:5.1f}% "
                  f"5分位{x.quantile(.05)*100:6.1f}% 最差{x.min()*100:6.1f}% "
                  f"胜率{(x > 0).mean()*100:3.0f}%")


if __name__ == "__main__":
    main()
