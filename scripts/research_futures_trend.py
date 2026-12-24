#!/usr/bin/env python3
"""商品期货趋势策略研究（第一版基线）。

数据：data/research_futures/main_continuous/*.parquet（国内商品期货主力连续日线，akshare 新浪接口）

第一版口径（写死，避免事后调参）：
  - 全部国内商品期货（剔除中金所股指/国债），每月末调仓；
  - 流动性过滤：20 日均成交量 >= 20000 手 且 20 日均持仓量 >= 20000 手；
  - 趋势信号（主策略）：sign(20日收益)+sign(60日收益)+sign(120日收益) 的均值（范围 -1~1）；
    稳健性对照：单一 20/60/120/252 日、MA20/MA60 交叉；
  - 多空双向：信号 >0 做多，<0 做空；60 日已实现波动率倒数分配风险权重；
  - 总名义敞口 sum|w|=1，单品种 |w|<=15%（迭代归一化）；
  - 信号在月末最后一个交易日收盘算，次一交易日收盘生效（shift 1）；
  - 月内权重自然漂移，不每日再平衡；调仓时按换手率收单边成本（默认 0.05%）；
  - 数据清洗：对每个品种的日收益做 ±return_cap（默认 ±10%）截尾后重建连续价格，
    避免主力换月跳变/明显错价（如淀粉 7→1924、纤维板 15 倍）污染趋势与波动；
    该处理会削掉少量极端真实行情，属研究局限。

用法：
  python scripts/research_futures_trend.py
  python scripts/research_futures_trend.py --start 2016-01-01 --end 2026-12-22 --cost 0.0005
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data" / "research_futures" / "main_continuous"
OUT_DIR = ROOT / "data" / "research_futures"
TD = 243


def load_panel(return_cap: float = 0.10):
    closes, vols, ois = [], [], []
    for f in sorted(DATA_DIR.glob("*.parquet")):
        code = f.stem
        df = pd.read_parquet(f)
        df["date"] = pd.to_datetime(df["date"])
        df = df.drop_duplicates("date").set_index("date").sort_index()
        s = pd.to_numeric(df["close"], errors="coerce")
        s = s[s > 0].dropna()
        if s.empty:
            continue
        # 截尾重建连续价格：只清洗收益，不改量仓
        ret = s.pct_change(fill_method=None)
        ret = ret.clip(-return_cap, return_cap)
        ret.iloc[0] = 0.0
        close_clean = s.iloc[0] * (1.0 + ret.fillna(0.0)).cumprod()
        closes.append(close_clean.rename(code))
        vols.append(pd.to_numeric(df["volume"], errors="coerce").rename(code))
        ois.append(pd.to_numeric(df["open_interest"], errors="coerce").rename(code))
    close = pd.concat(closes, axis=1, sort=True).sort_index()
    volume = pd.concat(vols, axis=1, sort=True).sort_index()
    oi = pd.concat(ois, axis=1, sort=True).sort_index()
    rets = close.pct_change(fill_method=None).fillna(0.0)
    return close, volume, oi, rets


def month_end_dates(index: pd.DatetimeIndex) -> pd.DatetimeIndex:
    s = pd.Series(index, index=index)
    out = s.groupby([index.year, index.month]).last()
    return pd.DatetimeIndex(sorted(out.values))


def indicators(close, volume, oi, rets):
    r20 = close / close.shift(20) - 1
    r60 = close / close.shift(60) - 1
    r120 = close / close.shift(120) - 1
    r252 = close / close.shift(252) - 1
    vol60 = rets.rolling(60, min_periods=40).std() * np.sqrt(TD)
    ma20 = close.rolling(20).mean()
    ma60 = close.rolling(60).mean()
    avg_vol = volume.rolling(20, min_periods=10).mean()
    avg_oi = oi.rolling(20, min_periods=10).mean()
    signals = {
        "tsmom_ens_20_60_120": (np.sign(r20) + np.sign(r60) + np.sign(r120)) / 3.0,
        "tsmom_20": np.sign(r20),
        "tsmom_60": np.sign(r60),
        "tsmom_120": np.sign(r120),
        "tsmom_252": np.sign(r252),
        "ma_20_60": pd.DataFrame(np.where(ma20 > ma60, 1.0, -1.0), index=close.index, columns=close.columns),
    }
    recent = close.notna().rolling(5, min_periods=1).sum() >= 3
    eligible = recent & (avg_vol >= 20000) & (avg_oi >= 20000) & r60.notna() & vol60.notna() & (vol60 > 0.02)
    return signals, eligible, vol60


def weights_for_month(sig, eligible, vol60, date):
    cols = eligible.columns
    e = eligible.loc[date].fillna(False).astype(bool)
    s = sig.loc[date].reindex(cols).fillna(0.0)
    v = vol60.loc[date].reindex(cols)
    raw = (s * e.astype(float)) / v
    raw = raw.replace([np.inf, -np.inf], np.nan).fillna(0.0)
    gross = raw.abs().sum()
    if gross <= 0:
        return pd.Series(0.0, index=cols)
    w = raw / gross
    # 单品种 15% 上限，超过则截断并重新归一化（保持总敞口=1）
    for _ in range(8):
        if (w.abs() <= 0.15 + 1e-12).all():
            break
        w = w.clip(-0.15, 0.15)
        g = w.abs().sum()
        if g > 0:
            w = w / g
    return w


def simulate(rets, rebalance_targets: dict, *, cost_per_side: float, start, end):
    cal = rets.index[(rets.index >= start) & (rets.index <= end)]
    cols = rets.columns
    nav = 1.0
    w = pd.Series(0.0, index=cols)
    rows = []
    turnover_total = 0.0
    for d in cal:
        cost = 0.0
        if d in rebalance_targets:
            target = rebalance_targets[d].reindex(cols).fillna(0.0)
            turnover = float((target - w).abs().sum())
            cost = turnover * cost_per_side
            turnover_total += turnover
            w = target.copy()
        r = rets.loc[d].reindex(cols).fillna(0.0)
        gross_ret = float((w * r).sum())
        port = gross_ret - cost
        nav *= (1.0 + port)
        denom = 1.0 + gross_ret
        if abs(denom) > 1e-12:
            w = w * (1.0 + r) / denom
        rows.append((d, nav, port, cost))
    df = pd.DataFrame(rows, columns=["date", "nav", "ret", "cost"]).set_index("date")
    return df, turnover_total


def perf(nav: pd.Series) -> dict:
    r = nav.pct_change().dropna()
    yrs = (nav.index[-1] - nav.index[0]).days / 365.25
    ann = (nav.iloc[-1] / nav.iloc[0]) ** (1 / yrs) - 1
    dd = (nav / nav.cummax() - 1).min()
    vol = float(r.std() * np.sqrt(TD))
    sharpe = float(r.mean() * TD / vol) if vol else np.nan
    calmar = float(ann / abs(dd)) if dd < 0 else np.nan
    return dict(ann=round(float(ann * 100), 2), mdd=round(float(dd * 100), 2),
                vol=round(vol * 100, 2), sharpe=round(sharpe, 2), calmar=round(calmar, 2))


def yearly(nav: pd.Series):
    r = (1 + nav.pct_change().fillna(0)).groupby(nav.index.year).prod() - 1
    return {str(k): round(float(v * 100), 2) for k, v in r.items()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2016-01-01")
    ap.add_argument("--end", default="2026-12-22")
    ap.add_argument("--cost", type=float, default=0.0005)
    ap.add_argument("--return-cap", type=float, default=0.10)
    ap.add_argument("--json", default=str(OUT_DIR / "backtest_results.json"))
    args = ap.parse_args()

    close, volume, oi, rets = load_panel(args.return_cap)
    signals, eligible, vol60 = indicators(close, volume, oi, rets)
    med = month_end_dates(close.index)
    med = med[(med >= pd.Timestamp(args.start) - pd.Timedelta(days=40)) & (med <= pd.Timestamp(args.end))]
    cal = rets.index[(rets.index >= args.start) & (rets.index <= args.end)]

    def make_targets(sig):
        out = {}
        for t in med:
            if t not in eligible.index:
                continue
            w = weights_for_month(sig, eligible, vol60, t)
            pos = cal.searchsorted(t, side="right")  # 次一交易日生效
            if pos < len(cal):
                out[cal[pos]] = w
        return out

    results = {}
    prim_nav = prim_turns = None
    for name, sig in signals.items():
        targets = make_targets(sig)
        nav, turns = simulate(rets, targets, cost_per_side=args.cost, start=args.start, end=args.end)
        p = perf(nav["nav"])
        results[name] = p
        print(f"{name:24s} {p}  annual_turnover={turns / max(1, (nav.index[-1]-nav.index[0]).days/365.25):.2f}x")
        if name == "tsmom_ens_20_60_120":
            prim_nav, prim_turns = nav, turns
            print("  yearly:", yearly(nav["nav"]))

    # 基准：所有 eligible 品种等权多头，月度调仓
    bench_targets = {}
    for t in med:
        if t not in eligible.index:
            continue
        e = eligible.loc[t].fillna(False).astype(bool)
        cols = e[e].index
        if len(cols) == 0:
            continue
        w = pd.Series(0.0, index=close.columns)
        w.loc[cols] = 1.0 / len(cols)
        pos = cal.searchsorted(t, side="right")
        if pos < len(cal):
            bench_targets[cal[pos]] = w
    nav_b, turns_b = simulate(rets, bench_targets, cost_per_side=args.cost, start=args.start, end=args.end)
    results["benchmark_long_only"] = perf(nav_b["nav"])
    print(f"{'benchmark_long_only':24s} {results['benchmark_long_only']}  annual_turnover={turns_b / max(1, (nav_b.index[-1]-nav_b.index[0]).days/365.25):.2f}x")

    # 成本敏感性（主策略）
    cost_sens = {}
    targets = make_targets(signals["tsmom_ens_20_60_120"])
    for c in (0.0, 0.0002, 0.0005, 0.001, 0.002):
        nav_c, _ = simulate(rets, targets, cost_per_side=c, start=args.start, end=args.end)
        cost_sens[str(c)] = perf(nav_c["nav"])
        print(f"cost={c:.4f} {cost_sens[str(c)]}")
    # 分段
    split = {}
    for label, a, b in (("2016-2021", "2016-01-01", "2021-12-31"), ("2022-2026", "2022-01-01", "2026-12-22")):
        sub = prim_nav["nav"][(prim_nav.index >= a) & (prim_nav.index <= b)]
        split[label] = perf(sub)
    print("split", split)
    print("bench yearly:", yearly(nav_b["nav"]))

    out = {"params": vars(args), "results": results, "primary_yearly": yearly(prim_nav["nav"]),
           "benchmark_yearly": yearly(nav_b["nav"]), "cost_sensitivity": cost_sens, "split": split,
           "annual_turnover": prim_turns / max(1, (prim_nav.index[-1]-prim_nav.index[0]).days/365.25)}
    Path(args.json).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    prim_nav.to_csv(OUT_DIR / "nav_trend_primary.csv")
    nav_b.to_csv(OUT_DIR / "nav_long_only.csv")
    print("saved", args.json)


if __name__ == "__main__":
    main()
