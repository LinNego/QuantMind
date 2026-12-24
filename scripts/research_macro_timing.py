#!/usr/bin/env python3
"""补数据后的第一版测试：华鑫「货币周期」思路叠加到现有微盘核心策略。

复现步骤：
  1. `data/research_macro/README.md` 列了 akshare 抓取的 Shibor3M / 1Y 国债 / M1M2 数据；
  2. 本脚本读取 `data/research_macro/macro_monthly.csv`；
  3. 用 `research_takeprofit.py` 的同一套 simulate 口径（微盘15、+20%止盈、成本、
     广度<30%、932365 开关）比较：
       - baseline
       - Shibor3M 与 1Y 国债都高于各自近 3 月均值（both_tight）→ e=min(e,0.5)
       - both_tight → e=min(e,0.3)
       - both_tight → e*0.5
       - 单独 Shibor3M tight → e=min(e,0.5)
       - 单独 1Y 国债 tight → e=min(e,0.5)

注意：这是样本内探索（2017-2026 共 117 期），改动月份仅约 15 个，且组合测试了多个规则；
结论只能作为候选线索，不能直接写入手册。
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
REPO = HERE.parent


def load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def perf(s: pd.Series) -> dict:
    r = s.pct_change().dropna()
    yrs = (s.index[-1] - s.index[0]).days / 365.25
    ann = (s.iloc[-1] / s.iloc[0]) ** (1 / yrs) - 1
    dd = (s / s.cummax() - 1).min()
    vol = float(r.std() * np.sqrt(252))
    out = {"ann": round(float(ann * 100), 2), "mdd": round(float(dd * 100), 2),
           "sharpe": round(float(ann / vol), 2) if vol else None,
           "calmar": round(float(ann / abs(dd)), 2)}
    for lab, a, b in (("2017-2021", "2017-01-01", "2021-12-31"),
                      ("2022-2026", "2022-01-01", "2026-10-31")):
        sub = s[(s.index >= a) & (s.index <= b)]
        if len(sub) > 2:
            out[lab] = perf_one(sub)
    return out


def perf_one(s: pd.Series) -> dict:
    r = s.pct_change().dropna()
    yrs = (s.index[-1] - s.index[0]).days / 365.25
    ann = (s.iloc[-1] / s.iloc[0]) ** (1 / yrs) - 1
    dd = (s / s.cummax() - 1).min()
    vol = float(r.std() * np.sqrt(252))
    return {"ann": round(float(ann * 100), 2), "mdd": round(float(dd * 100), 2),
            "sharpe": round(float(ann / vol), 2) if vol else None,
            "calmar": round(float(ann / abs(dd)), 2)}


def main() -> None:
    tp = load("tp", "research_takeprofit.py")
    bl = tp.load_bl()
    panel = tp.ensure_cache(bl, False)
    con = bl.connect(tp.DATA_DIR)
    plan = bl.build_plan(con)
    pool = tp.build_pool(bl, panel)
    picks = tp.build_picks(pool)
    rank = tp.build_rank(pool)
    exp = tp.build_exposure(bl, con, plan)
    breadth = tp.build_breadth(con, 20)
    exp_b = {d: (min(e, 0.3) if breadth.get(int(d), 100.0) < 30.0 else e) for d, e in exp.items()}
    fcf = pd.read_parquet(REPO / "refdata/index_932365.parquet")["close"]
    fcf.index = pd.to_datetime(fcf.index)
    strong = (fcf > fcf.rolling(200).mean()).fillna(False)
    exp_fcf = {}
    for d, e in exp_b.items():
        s_strong = bool(strong.reindex(strong.index, method="ffill").get(pd.Timestamp(str(int(d))), False))
        if s_strong and breadth.get(int(d), 100.0) < 30.0:
            e = 0.0
        exp_fcf[d] = e
    macro = pd.read_csv(REPO / "data/research_macro/macro_monthly.csv", parse_dates=["date"]).set_index("date")
    macro.index = macro.index + pd.offsets.MonthEnd(0)
    sig = pd.DataFrame({"signal_dt": [int(d) for d in exp_fcf]})
    sig["month"] = pd.to_datetime(sig.signal_dt.astype(str)).dt.to_period("M").dt.to_timestamp("M")
    m = sig.merge(macro, left_on="month", right_index=True, how="left")
    m["both_t3"] = m.tight_3me.astype(bool) & m.cgb_tight_3me.astype(bool)
    flags = {int(r.signal_dt): bool(r.both_t3) for r in m.itertuples()}
    daily = tp.build_daily(con, sorted(picks.symbol.unique()), int(plan.entry_dt.min()), int(plan.exit_dt.max()))
    cal = sorted({int(d) for df in daily.values() for d in df.index})
    aw = {d: 0.042 / 243 for d in cal}
    rules = {
        "baseline": lambda e, f: e,
        "both_tight_cap05": lambda e, f: min(e, 0.5) if f else e,
        "both_tight_cap03": lambda e, f: min(e, 0.3) if f else e,
        "both_tight_halve": lambda e, f: e * 0.5 if f else e,
    }
    for name, fn in rules.items():
        expo = {d: float(fn(exp_fcf[d], flags.get(d, False))) for d in exp_fcf}
        nav, _ = tp.simulate(plan, picks, daily, expo, tp=0.20, start=20170101, end=20261030,
                             rebuy=False, rank=rank, refill=False, cost=None, aw=aw)
        nav["dt"] = pd.to_datetime(nav["dt"].astype(str))
        s = pd.to_numeric(nav.set_index("dt")["nav"], errors="coerce").dropna()
        s = s[~s.index.duplicated(keep="last")].sort_index()
        print(name, json.dumps(perf(s), ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
