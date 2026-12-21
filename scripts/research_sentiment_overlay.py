#!/usr/bin/env python3
"""A 方案：市场情绪叠加过滤，看能不能给核心 / 全策略加分。

假设：广度>=50%（市场不恐慌）但情绪<=0（涨停/量能/溢价等偏冷）时，e 减半。
对照：基线 / 情绪过滤 / 情绪单独过滤。

用法
----
    python scripts/research_sentiment_overlay.py
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
REF = REPO / "refdata"
sys.path.insert(0, str(HERE))

import research_dip_reversal as R  # noqa: E402
from research_sentiment_index import build_sentiment  # noqa: E402

BOND = 0.042


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def perf(nav: pd.Series) -> dict:
    r = nav.pct_change().dropna()
    yrs = len(r) / 243
    cagr = (nav.iloc[-1] / nav.iloc[0]) ** (1 / yrs) - 1
    mdd = (nav / nav.cummax() - 1).min()
    return {
        "年化": cagr,
        "回撤": mdd,
        "Calmar": cagr / abs(mdd),
        "波动": r.std() * np.sqrt(243),
    }


def main() -> None:
    df = R.add_features(R.load_panel())
    sent = build_sentiment(df)
    px, _, _ = R.market_state(df)

    tp = load_module("tp", HERE / "research_takeprofit.py")
    bl = tp.load_bl()
    panel = tp.ensure_cache(bl, False)
    con = bl.connect(tp.DATA_DIR)
    plan = bl.build_plan(con)
    pool = tp.build_pool(bl, panel)
    picks = tp.build_picks(pool)
    rank = tp.build_rank(pool)
    exp = tp.build_exposure(bl, con, plan)
    breadth = tp.build_breadth(con, 20)

    def sent_at(d: int) -> float:
        ts = pd.Timestamp(str(int(d)))
        return float(sent["composite"].reindex(sent.index).ffill().get(ts, 0.0))

    base_exp = {
        d: (min(e, 0.3) if breadth.get(int(d), 100.0) < 30.0 else e)
        for d, e in exp.items()
    }
    variants = {
        "基线（只有广度）": base_exp,
        "情绪过滤：广度≥50% 且 情绪≤0 → e×0.5": {
            d: (
                e * 0.5 if breadth.get(int(d), 100.0) >= 50.0 and sent_at(d) <= 0 else e
            )
            for d, e in base_exp.items()
        },
        "情绪单独：情绪≤0 → e×0.5（不看广度）": {
            d: (e * 0.5 if sent_at(d) <= 0 else e) for d, e in base_exp.items()
        },
        "情绪过滤 + 广度≥70% 才减": {
            d: (
                e * 0.5 if breadth.get(int(d), 100.0) >= 70.0 and sent_at(d) <= 0 else e
            )
            for d, e in base_exp.items()
        },
    }
    # 打印每个变体触发的月份数
    for name, e in variants.items():
        n = sum(1 for d in e if e[d] != base_exp[d])
        print(f"{name}: 改了 {n} 个月的 e")

    daily = tp.build_daily(
        con,
        sorted(picks.symbol.unique()),
        int(plan.entry_dt.min()),
        int(plan.exit_dt.max()),
    )
    cal = sorted({int(d) for df_ in daily.values() for d in df_.index})
    aw = dict.fromkeys(cal, BOND / 243)

    cores = {}
    for name, e in variants.items():
        nav, _ = tp.simulate(
            plan,
            picks,
            daily,
            e,
            tp=0.20,
            start=20170101,
            end=20261030,
            rebuy=False,
            rank=rank,
            refill=False,
            cost=None,
            aw=aw,
        )
        nav["dt"] = pd.to_datetime(nav.dt.astype(str))
        cores[name] = nav.set_index("dt").sort_index()
        q = perf(cores[name]["nav"])
        print(
            f"\n{name}\n  核心 年化 {q['年化']:.2%} · 回撤 {q['回撤']:.2%} · "
            f"波动 {q['波动']:.2%} · Calmar {q['Calmar']:.2f}"
        )

    # 卫星：①5 + ②15
    rs = load_module("rs", HERE / "research_satellite.py")
    close = rs.load_close()
    C = load_module("C", HERE / "research_satellite_combo.py")
    s2, info2, _ = C.build_new_leg(df, px, 20, 10, "mv")
    r2 = s2.pct_change()
    print("\n[全策略：核心 + ①5% + ②15%]")
    print(
        f"{'方案':<36}{'核心年化':>9}{'回撤':>9}{'全策略年化':>11}{'回撤':>9}{'Calmar':>9}"
    )
    for name, nav in cores.items():
        ctx = rs.Ctx(nav=nav, close=close, legacy=False)
        w1, c1 = rs.sat1(ctx, limit_down=100, gap_max=0.03)
        core = nav["nav"].pct_change(fill_method=None).fillna(0)
        s1 = (c1 / w1.replace(0, np.nan)).fillna(0.0)
        idx = core.index.intersection(pd.DatetimeIndex(df["dt"].unique()))
        core = core.reindex(idx)
        t1 = w1.reindex(idx).fillna(0) * 0.5 * (s1.reindex(idx).fillna(0) - R.BOND)
        t2 = 0.15 * (r2.reindex(idx).fillna(0) - R.BOND)
        r = (core + t1 + t2).dropna()
        q0, q1 = perf(nav["nav"]), perf((1 + r).cumprod())
        print(
            f"{name:<36}{q0['年化']:>9.2%}{q0['回撤']:>9.2%}"
            f"{q1['年化']:>11.2%}{q1['回撤']:>9.2%}{q1['Calmar']:>9.2f}"
        )


if __name__ == "__main__":
    main()
