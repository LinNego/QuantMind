#!/usr/bin/env python3
"""卫星组合的量化体检：夏普/IR、超额 Calmar、回撤修复、成本敏感性、样本外、风格归因。

评估对象（2026-12-07 推荐配置）：
    核心（b30，有广度） + ① 5% + ② 个股超跌 15%

用法
----
    python scripts/research_satellite_metrics.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))

import research_dip_reversal as R  # noqa: E402
import research_satellite_combo as C  # noqa: E402


def idx_ret(path: Path, index: pd.Index) -> pd.Series:
    """refdata 里的指数列名不统一（close / c），统一成日收益。"""
    d = pd.read_parquet(path)
    d.columns = [str(c).lower() for c in d.columns]
    if "date" in d.columns:
        d = d.set_index("date")
    d.index = pd.DatetimeIndex(d.index)
    px = d["close"] if "close" in d.columns else d["c"]
    return px.pct_change().reindex(index).fillna(0.0)


def perf(nav: pd.Series) -> dict:
    r = nav.pct_change().dropna()
    yrs = len(r) / 243
    cagr = nav.iloc[-1] ** (1 / yrs) - 1
    vol = r.std() * np.sqrt(243)
    dd = (nav / nav.cummax() - 1).min()
    return {"CAGR": cagr, "vol": vol, "Sharpe": r.mean() * 243 / vol,
            "MDD": dd, "Calmar": cagr / abs(dd)}


def main() -> None:
    df = R.add_features(R.load_panel())
    px, _, _ = R.market_state(df)
    core, w1, s1, idx, _ = C.load_sat1(REPO / "refdata/core_nav_b30.parquet")
    s, info, _ = C.build_new_leg(df, px, 20, 10, "mv")
    dates = core.index.intersection(pd.DatetimeIndex(df["dt"].unique()))
    core = core.reindex(dates)
    t1 = (w1.reindex(dates).fillna(0) * 0.5 * (s1.reindex(dates).fillna(0) - R.BOND)).fillna(0)
    t2 = (0.15 * (s.pct_change().reindex(dates).fillna(0) - R.BOND)).fillna(0)
    r = (core + t1 + t2).dropna()
    nav = (1 + r).cumprod()
    p = perf(nav)
    yrs = len(r) / 243
    m = (1 + r).resample("ME").prod() - 1
    down = r[r < 0].std() * np.sqrt(243)

    print(f"样本 {r.index[0]:%Y-%m-%d} ~ {r.index[-1]:%Y-%m-%d}（{len(r)} 天 / {len(m)} 月）")
    print(f"\n[1] 基础")
    print(f"  CAGR {p['CAGR']:.2%} | 波动 {p['vol']:.2%} | Sharpe {p['Sharpe']:.2f} | "
          f"Sortino {p['CAGR'] / down:.2f} | Calmar {p['Calmar']:.2f} | MDD {p['MDD']:.2%}")
    print(f"  月胜率 {(m > 0).mean():.1%} | 最差月 {m.min():.2%} | 最好月 {m.max():.2%} | "
          f"月偏度 {m.skew():.2f} | 月 CVaR95 {m[m <= m.quantile(.05)].mean():.2%}")

    zz = idx_ret(REPO / "refdata/index_zz2000.parquet", r.index)
    hs = idx_ret(REPO / "refdata/index_沪深300.parquet", r.index)
    zz1k = idx_ret(REPO / "refdata/index_中证1000.parquet", r.index)
    cyb = idx_ret(REPO / "refdata/index_cyb.parquet", r.index)
    fcf = idx_ret(REPO / "refdata/index_932365.parquet", r.index)
    ew = (px / px.ffill().shift(1) - 1).mean(axis=1).reindex(r.index).fillna(0)

    print(f"\n[2] 夏普 / 信息比率（相对基准）")
    for b, name in ((zz, "国证2000"), (ew, "等权主板"), (zz1k, "中证1000")):
        ex = r - b
        ir = ex.mean() * 243 / (ex.std() * np.sqrt(243))
        rel = ((1 + r) / (1 + b)).cumprod()
        reldd = (rel / rel.cummax() - 1).min()
        ex_cagr = rel.iloc[-1] ** (1 / yrs) - 1
        beta = np.cov(r, b)[0, 1] / np.var(b)
        print(f"  vs {name:8s} 超额 {ex_cagr:6.2%}/年 | IR {ir:5.2f} | beta {beta:.2f} | "
              f"相关 {np.corrcoef(r, b)[0, 1]:.2f} | 跟踪误差 {ex.std() * np.sqrt(243):5.2%}")
        print(f"  {'':13s}超额 MDD {reldd:6.2%} → 超额 Calmar {ex_cagr / abs(reldd):5.2f}")

    print(f"\n[3] 最大回撤修复")
    navm = nav.copy()
    peak = navm.cummax()
    under = navm < peak
    start = None
    spells = []
    for d, u in under.items():
        if u and start is None:
            start = d
        if not u and start is not None:
            spells.append((d - start))
            start = None
    if spells:
        print(f"  已完成修复 {len(spells)} 次 | 最长 {max(spells).days} 天 | 平均 {np.mean([x.days for x in spells]):.0f} 天")
    print(f"  当前是否在水下：{bool(under.iloc[-1])}" + (
        f"（已 {int((navm.index[-1] - start).days)} 天）" if under.iloc[-1] and start is not None else ""))

    print(f"\n[4] 换手与成本敏感性")
    print(f"  ② 交易 {info['n']} 笔 / {yrs:.1f} 年 = {info['n'] / yrs:.1f} 笔/年；单笔往返 0.27%")
    for label, mult in (("0.27%（基准）", 1), ("0.54%", 2), ("1.00%", 3.7)):
        R.BUY_COST, R.SELL_COST = 0.0011 * mult, 0.0016 * mult
        s2, i2, _ = C.build_new_leg(df, px, 20, 10, "mv")
        t2b = (0.15 * (s2.pct_change().reindex(dates).fillna(0) - R.BOND)).fillna(0)
        rb = (core + t1 + t2b).dropna()
        nb = (1 + rb).cumprod()
        q = perf(nb)
        print(f"  {label:12s} ②腿自身 {i2['ann']:6.2%} | 组合 CAGR {q['CAGR']:6.2%} | "
              f"MDD {q['MDD']:6.2%} | Calmar {q['Calmar']:.2f}")
    R.BUY_COST, R.SELL_COST = 0.0011, 0.0016

    print(f"\n[5] 样本内 / 样本外")
    for lab, a, b in (("2017-2021", "2017-01-01", "2021-12-31"),
                      ("2022-2026", "2022-01-01", "2026-12-31")):
        x = r.loc[a:b]
        q = perf((1 + x).cumprod())
        print(f"  {lab}: CAGR {q['CAGR']:6.2%} | 波动 {q['vol']:5.2%} | "
              f"Sharpe {q['Sharpe']:5.2f} | MDD {q['MDD']:6.2%} | Calmar {q['Calmar']:5.2f}")

    print(f"\n[6] 风格归因（4 因子，日频）")
    X = np.column_stack([np.ones(len(r)), hs, zz - hs, fcf - hs, cyb - hs])
    coef = np.linalg.lstsq(X, r.values, rcond=None)[0]
    resid = r.values - X @ coef
    r2 = 1 - resid.var() / r.values.var()
    for name, c in zip(
        ["alpha", "市场(沪深300)", "规模(国证2000-300)", "价值(932365-300)", "成长(创业板-300)"],
        coef,
    ):
        print(f"  {name:20s} {c * 243 if name == 'alpha' else c:8.3f}" + ("  /年" if name == "alpha" else ""))
    print(f"  R² {r2:.2f} | 残差年化波动 {resid.std() * np.sqrt(243):.2%}")


if __name__ == "__main__":
    main()
