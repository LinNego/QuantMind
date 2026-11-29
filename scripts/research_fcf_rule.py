#!/usr/bin/env python3
"""复现「自由现金流指数（932365）规则」的 +1.61pp

口径（**这是关键，之前没说清**）：
    1. 基线不是国证2000，是**本策略的真实组合 NAV**（/tmp/sat_core_nav.parquet）
       它 = 微盘 e（含广度） + 止盈20% + 整手约束 + 全天候（合成债 4.2%）
    2. 从这个 NAV 反推「微盘日收益」：
           core = E·mc + (1−E)·bond   →   mc = (core − (1−E)·bond) / E
       E 是月度目标仓位（下月生效），日频 ffill
    3. 用新的 E' 重组：port = E'·mc + (1−E')·bond
    4. bond = 4.2%/243（合成债腿，和手册一致）

    所以：+1.61pp 是「同一个微盘组合、只改仓位规则」的差，
          不是「买国证2000」的差，也不是「买新股票池」的差。

用法：
    python scripts/research_fcf_rule.py            # 出对比表
    python scripts/research_fcf_rule.py --detail   # 加触发月明细
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parent.parent
REF = REPO / "refdata"
BOND = 0.042 / 243


def load() -> tuple[pd.Series, pd.Series, pd.Series]:
    """返回 (核心日收益, 月度 e, 932365 日线)

    注意：e 必须保持在**月度**索引上做规则，再 ffill 到日频。
    直接在日频上套规则会把同一个月判断 20 次，结果完全不同。
    """
    nav = pd.read_parquet(REF / "core_nav.parquet")
    nav.index = pd.to_datetime(nav.index)
    nav = nav.sort_index()
    core = nav.nav.pct_change().fillna(0)

    e = pd.read_parquet(REF / "exposure.parquet")["e"]
    e.index = pd.to_datetime(e.index.astype(str))
    idx = pd.read_parquet(REF / "index_932365.parquet")["close"]
    return core, e, idx


def cash_strong_monthly(idx: pd.Series, exposure_index: pd.DatetimeIndex) -> pd.Series:
    """月末口径：932365 收盘 > 自己的 MA200"""
    cm = idx.resample("ME").last()
    cm.index = cm.index.to_period("M")
    mm = idx.rolling(200).mean().resample("ME").last()
    mm.index = mm.index.to_period("M")
    strong_m = cm > mm
    periods = pd.to_datetime(exposure_index).to_period("M")
    return pd.Series([bool(strong_m.get(p, False)) for p in periods], index=exposure_index)


def build_exposure(e: pd.Series, strong: pd.Series, mode: str) -> pd.Series:
    """在**月度**索引上套规则；mode: base / zero(→0) / half(→×0.5)"""
    out = {}
    for d in e.index:
        v = e[d]
        s = bool(strong.get(d, False))
        if mode == "zero" and s and v <= 0.30 + 1e-9:
            v = 0.0
        elif mode == "half" and s and v <= 0.30 + 1e-9:
            v = v * 0.5
        out[d] = v
    return pd.Series(out).reindex(e.index)


def to_daily(e: pd.Series, core: pd.Series) -> pd.Series:
    return e.reindex(core.index).ffill().bfill()


def microcap_returns(core: pd.Series, E_base: pd.Series) -> pd.Series:
    """**只用基准 E 反推一次**微盘日收益，之后所有规则都复用这条序列。"""
    return ((core - (1 - E_base) * BOND) / E_base.replace(0, np.nan)).fillna(0)


def backtest(E: pd.Series, mc: pd.Series, label: str) -> tuple[float, float, float]:
    port = E * mc + (1 - E) * BOND
    eq = (1 + port).cumprod()
    yrs = len(port) / 243
    cagr = eq.iloc[-1] ** (1 / yrs) - 1
    mdd = (eq / eq.cummax() - 1).min()
    print(f"{label:<34}{cagr:>+9.2%}{mdd:>10.2%}{cagr / abs(mdd):>9.2f}{E.mean():>8.2f}")
    return cagr, mdd, cagr / abs(mdd)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--detail", action="store_true")
    args = ap.parse_args()

    core, e, idx = load()
    strong = cash_strong_monthly(idx, e.index)
    hit = strong & (e <= 0.30 + 1e-9)
    print(f"样本 {len(core)} 天 ({core.index.min().date()} ~ {core.index.max().date()})")
    print(f"月末数 {len(e)}；932365 强 {strong.sum()} 个；e<=0.3 {int((e <= 0.30 + 1e-9).sum())} 个")
    print(f"两者同时 {int(hit.sum())} 个月（规则生效期）\n")

    E_base = to_daily(e, core)
    mc = microcap_returns(core, E_base)          # ★ 只反推一次

    print(f"{'规则':<34}{'年化':>9}{'回撤':>10}{'Calmar':>9}{'e均值':>8}")
    print("-" * 70)
    backtest(E_base, mc, "基准（MA200 + 广度）")
    backtest(to_daily(build_exposure(e, strong, "zero"), core), mc, "现金流强 且 e<=0.3 → e=0")
    backtest(to_daily(build_exposure(e, strong, "half"), core), mc, "现金流强 且 e<=0.3 → e×0.5")

    if args.detail:
        hs = [d for d in e.index if bool(strong.get(d, False)) and e[d] <= 0.30 + 1e-9]
        print(f"\n触发的月末（{len(hs)} 个，下月 e 清零）：")
        for d in hs:
            print(f"  {d.date()}  原e={e[d]:.1f}")

    print("\n注意：")
    print("  1) 基线是策略真实 NAV（微盘+止盈+整手+债腿），不是国证2000")
    print("  2) mc 由 NAV 反推，隐含「e 按目标仓位执行」的近似；整手/止盈造成的偏离已含在 core 里")
    print("  3) 债腿用合成 4.2%，与手册一致")
    print("  4) 微盘收益只从基准 E 反推一次，所有规则复用（否则重组会退化成基准）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
