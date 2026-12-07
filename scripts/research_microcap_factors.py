#!/usr/bin/env python3
"""微盘池内的选股检验：低 PB / 高股息 / 两者复合 / 随机，能不能跑赢池内等权。

口径
----
* 池：主板非 ST、上市 ≥120 天、股价 ≥1.5 元、5 日均额 ≥2,000 万、总市值 ≤50 亿；
* 信号：每月最后一个交易日收盘，按因子取 top 30，**次日开盘买入**，持有一个月；
* 收益：后复权（含分红送转），等权，扣单边 0.175%（往返 0.35%）；
* 基准：同池等权（每月全部成分股等权持有）；
* 因子：
    - 低 PB：pb 升序
    - 高股息：dividend_rate 降序
    - 复合：pb 升序排名 + 股息降序排名，取平均
    - 随机：固定种子随机 30 只（作为「选股有没有用」的对照组）
* 同时输出每月截面 Spearman IC 和 top30−池 的超额。

用法
----
    python scripts/research_microcap_factors.py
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

COST = 0.0035  # 往返
TOPN = 30
FCOLS = ["symbol", "pb", "dividend_rate", "total_mv", "amount_ma_5", "list_date", "is_st"]


def month_end_dates(df: pd.DataFrame) -> list[pd.Timestamp]:
    d = df.groupby(df["dt"].dt.to_period("M"))["dt"].max()
    return [pd.Timestamp(x) for x in d.values]


def load_factors(dates: list[pd.Timestamp]) -> pd.DataFrame:
    parts = []
    for d in dates:
        f = R.FEAT / f"dt={d:%Y%m%d}" / "data.parquet"
        if not f.exists():
            continue
        x = pd.read_parquet(f, columns=FCOLS)
        x["dt"] = d
        parts.append(x)
    fac = pd.concat(parts, ignore_index=True)
    fac["list_date"] = pd.to_numeric(fac["list_date"], errors="coerce")
    return fac


def main() -> None:
    df = R.add_features(R.load_panel())
    px = df.pivot_table(index="dt", columns="symbol", values="a_close")
    close = df.pivot_table(index="dt", columns="symbol", values="close")
    dates = month_end_dates(df)
    print(f"调仓期 {len(dates)} 个月 · {dates[0]:%Y-%m-%d} ~ {dates[-1]:%Y-%m-%d}")

    fac = load_factors(dates)
    # 合并信号日的价格/成交额（不复权收盘用于股价过滤）
    sig_px = df[["symbol", "dt", "close", "amount"]].rename(columns={"amount": "amt"})
    fac = fac.merge(sig_px, on=["symbol", "dt"], how="left")
    fac["age_days"] = (
        pd.to_datetime(fac["dt"].astype(str)) - pd.to_datetime(fac["list_date"], errors="coerce")
    ).dt.days

    rows, ics = [], []
    for i, d in enumerate(dates[:-1]):
        d2 = dates[i + 1]
        s = fac[fac["dt"] == d].copy()
        s = s[
            (~s["is_st"].fillna(0).astype(bool))
            & (s["total_mv"].between(0, 5e9))
            & (s["close"] >= 1.5)
            & (s["amount_ma_5"].fillna(0) >= 2000)
            & (s["age_days"] >= 120)
            & s["pb"].notna()
            & (s["pb"] > 0)
        ]
        if len(s) < 60:
            continue
        ret = (px.loc[d2] / px.loc[d] - 1).reindex(s["symbol"]).to_numpy()
        ok = np.isfinite(ret)
        s, ret = s[ok], ret[ok]
        if len(s) < 60:
            continue

        def take(key: pd.Series, asc: bool) -> float:
            idx = key.sort_values(ascending=asc).index[:TOPN]
            return float(np.mean(ret[s.index.get_indexer(idx)])) - COST

        comp = s["pb"].rank(ascending=True) + s["dividend_rate"].fillna(0).rank(ascending=False)
        mv_rank = s["total_mv"].rank(ascending=True)
        def take_in(pool_mask: pd.Series, key: pd.Series, n: int) -> float:
            sub = key[pool_mask]
            idx = sub.sort_values(ascending=True).index[:n]
            return float(np.mean(ret[s.index.get_indexer(idx)])) - COST

        pool_ret = float(np.mean(ret)) - COST
        rows.append({
            "dt": d, "n": len(s), "池等权": pool_ret,
            "低PB": take(s["pb"], True),
            "高股息": take(s["dividend_rate"].fillna(0), False),
            "复合": take(
                s["pb"].rank(ascending=True) + s["dividend_rate"].fillna(0).rank(ascending=False),
                True,
            ),
            "随机": float(np.mean(ret[np.random.default_rng(i).choice(len(ret), TOPN, replace=False)])) - COST,
            "最小15": take_in(mv_rank <= 100, mv_rank, 15),
            "最小100内复合15": take_in(mv_rank <= 100, comp, 15),
            "最小300内复合15": take_in(mv_rank <= 300, comp, 15),
        })
        ics.append({
            "dt": d,
            "IC_PB": s["pb"].rank().corr(pd.Series(ret, index=s.index).rank()),
            "IC_DIV": s["dividend_rate"].fillna(0).rank().corr(pd.Series(ret, index=s.index).rank()),
        })

    res = pd.DataFrame(rows).set_index("dt")
    print(f"有效调仓 {len(res)} 期 · 池内平均 {res['n'].mean():.0f} 只\n")

    def stat(s: pd.Series) -> tuple:
        nav = (1 + s).cumprod()
        yrs = len(s) / 12
        cagr = nav.iloc[-1] ** (1 / yrs) - 1
        vol = s.std() * np.sqrt(12)
        mdd = (nav / nav.cummax() - 1).min()
        return cagr, vol, cagr / (mdd if mdd else np.nan), mdd

    print(f"{'组合':<8}{'年化':>9}{'波动':>9}{'Calmar':>9}{'回撤':>10}{'超额/月':>9}{'胜率':>8}")
    for col in ["池等权", "低PB", "高股息", "复合", "随机", "最小15", "最小100内复合15", "最小300内复合15"]:
        c, v, cal, m = stat(res[col])
        ex = (res[col] - res["池等权"]).mean()
        win = (res[col] > res["池等权"]).mean()
        print(f"{col:<8}{c:>9.2%}{v:>9.2%}{cal:>9.2f}{m:>10.2%}{ex:>9.2%}{win:>8.1%}")

    ic = pd.DataFrame(ics).set_index("dt")
    print(f"\n截面 IC（月均 / t / 胜率）：")
    for col in ["IC_PB", "IC_DIV"]:
        x = ic[col].dropna()
        print(f"  {col}: {x.mean():+.3f} / t={x.mean() / (x.std() / np.sqrt(len(x))):+.2f} / "
              f"正比例 {(x > 0).mean():.1%}")

    print(f"\n分年（最小100内复合15 − 最小15）：")
    ex = (res["最小100内复合15"] - res["最小15"]).groupby(res.index.year).sum()
    print("  " + " · ".join(f"{y}:{v:+.1%}" for y, v in ex.items()))


if __name__ == "__main__":
    main()
