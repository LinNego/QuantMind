#!/usr/bin/env python3
"""重建「有广度 / 无广度」两条核心 NAV，供卫星组合做回撤对照。

背景
----
手册附录 B 的 29.81% 是旧版（纳指/4 ETF/无广度）口径，和现在的核心不可比。
为了回答「去掉广度能多赚多少、回撤多多少」，必须用**同一条债腿、同一套成本**
各跑一遍，否则数字对不上。

口径
----
* 债腿：合成 4.2%/年（每日 0.042/243）。入库的 `core_nav.parquet` 用的也是这条
  ——从它的 cash 列反解出来，中位数正好是 0.000173/日，所以两条核心直接可比；
* 其余全部复用 `research_takeprofit.simulate`：微盘 15 只、月调仓、+20% 止盈、
  买卖分两天、成本 0.11%/0.16%；
* 唯一差别：`core_nav_b30` 在广度<30% 时 e≤0.3，`core_nav_nb` 不做这个压缩。

输出（入库 refdata/）
--------------------
    refdata/aw_bond42.csv          合成债腿（dt,aw_ret）
    refdata/core_nav_b30.parquet   有广度（应与入库的 core_nav.parquet 一致）
    refdata/core_nav_nb.parquet    无广度

用法
----
    python scripts/build_core_nav_variants.py
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
REF = REPO / "refdata"
sys.path.insert(0, str(HERE))

BOND = 0.042


def load_tp():
    spec = importlib.util.spec_from_file_location("tp", HERE / "research_takeprofit.py")
    tp = importlib.util.module_from_spec(spec)
    sys.modules["tp"] = tp
    spec.loader.exec_module(tp)
    return tp


def perf(nav: pd.Series) -> dict:
    r = nav.pct_change().dropna()
    yrs = len(r) / 243
    cagr = (nav.iloc[-1] / nav.iloc[0]) ** (1 / yrs) - 1
    mdd = (nav / nav.cummax() - 1).min()
    vol = r.std() * (243**0.5)
    return {"年化": cagr, "回撤": mdd, "波动": vol, "夏普": r.mean() * 243 / vol,
            "Calmar": cagr / abs(mdd)}


def main() -> None:
    tp = load_tp()
    bl = tp.load_bl()
    panel = tp.ensure_cache(bl, False)
    con = bl.connect(tp.DATA_DIR)
    plan = bl.build_plan(con)
    pool = tp.build_pool(bl, panel)
    picks = tp.build_picks(pool)
    rank = tp.build_rank(pool)
    exp = tp.build_exposure(bl, con, plan)
    breadth = tp.build_breadth(con, 20)

    daily = tp.build_daily(
        con, sorted(picks.symbol.unique()), int(plan.entry_dt.min()), int(plan.exit_dt.max())
    )
    # 债腿必须覆盖**每一个交易日**：simulate 用 searchsorted 取净值，
    # 只给调仓日会让两次调仓之间 gain 一次性跳完（实测把 26.2% 压成 24.0%）。
    cal = sorted({int(d) for df in daily.values() for d in df.index})
    aw = {d: BOND / 243 for d in cal}
    pd.DataFrame({"dt": cal, "aw_ret": [aw[d] for d in cal]}).to_csv(
        REF / "aw_bond42.csv", index=False
    )
    exp_b = {d: (min(e, 0.3) if breadth.get(int(d), 100.0) < 30.0 else e)
             for d, e in exp.items()}

    # 风格开关（手册 §12.6.5）：932365 在自己的 MA200 上方 且 广度<30% → e=0
    fcf = pd.read_parquet(REF / "index_932365.parquet")["close"]
    fcf.index = pd.to_datetime(fcf.index)
    fcf_ma = fcf.rolling(200).mean()
    strong = (fcf > fcf_ma).fillna(False)
    exp_fcf = {}
    for d, e in exp_b.items():
        ts = pd.Timestamp(str(int(d)))
        s_strong = bool(strong.reindex(strong.index, method="ffill").get(ts, False))
        if s_strong and breadth.get(int(d), 100.0) < 30.0:
            e = 0.0
        exp_fcf[d] = e
    n_off = sum(1 for d in exp_fcf if exp_fcf[d] == 0 and exp_b[d] != 0)
    print(f"932365 开关：{n_off} 个月把 e 打到 0")

    out = {}
    for name, e in (("b30", exp_b), ("b30fcf", exp_fcf), ("nb", exp)):
        nav, _ = tp.simulate(
            plan, picks, daily, e, tp=0.20, start=20170101, end=20261030,
            rebuy=False, rank=rank, refill=False, cost=None, aw=aw,
        )
        nav["dt"] = pd.to_datetime(nav.dt.astype(str))
        nav = nav.set_index("dt").sort_index()
        nav.to_parquet(REF / f"core_nav_{name}.parquet")
        p = perf(nav["nav"])
        out[name] = nav
        print(f"core_nav_{name}: 年化 {p['年化']:.2%} · 回撤 {p['回撤']:.2%} · "
              f"夏普 {p['夏普']:.2f} · Calmar {p['Calmar']:.2f}")

    old = pd.read_parquet(REF / "core_nav.parquet")["nav"]
    p = perf(old)
    print(f"入库 core_nav（对照）: 年化 {p['年化']:.2%} · 回撤 {p['回撤']:.2%}")
    print("\n→ refdata/aw_bond42.csv · core_nav_b30.parquet · core_nav_nb.parquet")


if __name__ == "__main__":
    main()
