#!/usr/bin/env python3
"""对照：微盘「最小 15」 vs 「最小 100 内按低 PB+高股息选 15」。

把两条选股规则各自接进同一套核心流程（广度择时 / 4 月空仓 / 1 月半仓 /
+20% 止盈 / 80-20 债腿 4.2%），再各自叠加 ①5% + 新②15%，比较全口径。

用法
----
    python scripts/research_factor_core.py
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

BOND = 0.042


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def picks_comp(pool: pd.DataFrame, k: int = 15, n: int = 100) -> pd.DataFrame:
    """最小的 n 只里，按（pb 升序 + 股息降序）综合排序取 k。"""
    out = []
    for _, g in pool.groupby("dt", sort=True):
        g = g.nsmallest(n, "total_mv").copy()
        g["key"] = g["pb"].rank(ascending=True, method="first") + g[
            "dividend_rate"
        ].fillna(0).rank(ascending=False, method="first")
        out.append(g.nsmallest(k, "key")[["dt", "symbol", "total_mv"]])
    return pd.concat(out, ignore_index=True)


def perf(nav: pd.Series) -> dict:
    r = nav.pct_change().dropna()
    yrs = len(r) / 243
    cagr = (nav.iloc[-1] / nav.iloc[0]) ** (1 / yrs) - 1
    dd = (nav / nav.cummax() - 1).min()
    return {
        "年化": cagr,
        "回撤": dd,
        "Calmar": cagr / abs(dd),
        "波动": r.std() * np.sqrt(243),
    }


def main() -> None:
    tp = load_module("tp", HERE / "research_takeprofit.py")
    bl = tp.load_bl()
    panel = tp.ensure_cache(bl, False)
    con = bl.connect(tp.DATA_DIR)
    plan = bl.build_plan(con)
    pool = tp.build_pool(bl, panel)
    exp = tp.build_exposure(bl, con, plan)
    breadth = tp.build_breadth(con, 20)
    exp = {
        d: (min(e, 0.3) if breadth.get(int(d), 100.0) < 30.0 else e)
        for d, e in exp.items()
    }
    cal = None
    picks_a = tp.build_picks(pool)
    picks_b = picks_comp(pool)
    print(f"标准 picks {len(picks_a)} 行 · 复合 picks {len(picks_b)} 行")

    syms = sorted(set(picks_a.symbol) | set(picks_b.symbol))
    daily = tp.build_daily(con, syms, int(plan.entry_dt.min()), int(plan.exit_dt.max()))
    cal = sorted({int(d) for df in daily.values() for d in df.index})
    aw = {d: BOND / 243 for d in cal}
    pd.DataFrame({"dt": cal, "aw_ret": [aw[d] for d in cal]}).to_csv(
        REF / "aw_bond42.csv", index=False
    )

    cores = {}
    for name, picks in (("A 最小15", picks_a), ("B 最小100内复合15", picks_b)):
        nav, _ = tp.simulate(
            plan,
            picks,
            daily,
            exp,
            tp=0.20,
            start=20170101,
            end=20261030,
            rebuy=False,
            rank=None,
            refill=False,
            cost=None,
            aw=aw,
        )
        nav["dt"] = pd.to_datetime(nav.dt.astype(str))
        cores[name] = nav.set_index("dt").sort_index()
        q = perf(cores[name]["nav"])
        print(
            f"{name}: 年化 {q['年化']:.2%} · 回撤 {q['回撤']:.2%} · "
            f"波动 {q['波动']:.2%} · Calmar {q['Calmar']:.2f}"
        )

    # ---- 卫星：① + 新② ----
    rs = load_module("rs", HERE / "research_satellite.py")
    close = rs.load_close()
    C = load_module("C", HERE / "research_satellite_combo.py")
    R = C.R
    df = R.add_features(R.load_panel())
    px, _, _ = R.market_state(df)
    s2, info2, _ = C.build_new_leg(df, px, 20, 10, "mv")
    r2 = s2.pct_change()

    print(
        f"\n{'方案':<20}{'核心':>9}{'核心回撤':>9}{'核心Calmar':>11}"
        f"{'+①5+②15':>11}{'回撤':>9}{'Calmar':>9}"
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
            f"{name:<20}{q0['年化']:>9.2%}{q0['回撤']:>9.2%}{q0['Calmar']:>11.2f}"
            f"{q1['年化']:>11.2%}{q1['回撤']:>9.2%}{q1['Calmar']:>9.2f}"
        )


if __name__ == "__main__":
    main()
