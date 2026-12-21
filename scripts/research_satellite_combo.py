#!/usr/bin/env python3
"""卫星组合回测：① 恐慌反弹 + 新腿（个股超跌），② 行业击球退役。

背景
----
2026-12-07 定：卫星② 行业击球下线，由「个股超跌 + 放量 + 当日信号数≥K」替代。
2026-12-21 换触发：首红+放量 → 当日涨≥5% 非涨停（20日跌≥20% 用当日收盘算）+ 当日≥20只。
理由：20% 预算下 ② 单行业要 5.75~6.5%，与新腿抢钱；实测 ② 在 10% 上限时
组合年化反而低于核心（见 docs/超跌反弹_个股_回测.md §十四）。

本脚本做三件事：
    --grid   ① 与 新腿 的组合网格（持有期 / K / 排序 / 权重），输出年化、回撤、Calmar
    --best   只打印 Calmar 最高的三组
    --scan   今天的信号扫描（2026-12-21 新触发）：读最近 40 个交易日，输出触发的股票与只数

口径
----
* 核心 NAV 读 refdata/core_nav.parquet（微盘 e + 广度 + 80/20）；
* ① 用 research_satellite.sat1（广度<15% 或 跌停>100，次日买创业板指，持 7 日）；
* 新腿（2026-12-21 换触发）：主板非 ST + 20 日跌 ≥20%（当日收盘算）+ 当日涨 ≥5% 且非涨停，
  当日同类信号数 ≥ 20 只才开仓，按市值最小取 5 只，持 10/20 日，不设止损止盈；
  可选：无上影线 (high−max(open,close))/close ≤ 0.3%；
* 组合 = 核心 + w1×(① − 债) + w2×(新腿 − 债)，w 是占总资产的比例；
* 硬约束：w1 + w2 ≤ 20%（手册卫星上限；30% 只作压力测试，不要直接用）。

用法
----
    python scripts/research_satellite_combo.py --grid
    python scripts/research_satellite_combo.py --scan
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))

import research_dip_reversal as R  # noqa: E402


def load_sat1(core_path: Path | None = None, close: pd.DataFrame | None = None):
    """复用 research_satellite.sat1，避免两套口径。"""
    spec = importlib.util.spec_from_file_location("rs", HERE / "research_satellite.py")
    rs = importlib.util.module_from_spec(spec)
    sys.modules["rs"] = rs
    spec.loader.exec_module(rs)
    nav = pd.read_parquet(core_path) if core_path else rs.load_core()
    close = rs.load_close() if close is None else close
    ctx = rs.Ctx(nav=nav, close=close, legacy=False)
    w1, c1 = rs.sat1(ctx, limit_down=100, gap_max=0.03)
    core = nav["nav"].pct_change(fill_method=None).fillna(0.0)
    sat1 = (c1 / w1.replace(0, np.nan)).fillna(0.0)
    return core, w1, sat1, nav.index, close


def combine(
    core: pd.Series,
    w1: pd.Series,
    s1: pd.Series,
    r_new: pd.Series,
    a1: float,
    a2: float,
) -> dict:
    """核心 + ①×a1/10% + 新腿×a2（新腿按占位口径）。"""
    idx = core.index
    w1s = w1.reindex(idx).fillna(0.0) * (a1 / 0.10)
    rn = r_new.reindex(idx).fillna(0.0)
    port = core + w1s * (s1.reindex(idx).fillna(0.0) - R.BOND) + a2 * (rn - R.BOND)
    eq = (1 + port).cumprod()
    yrs = len(port) / 243
    cagr = float(eq.iloc[-1] ** (1 / yrs) - 1)
    mdd = float((eq / eq.cummax() - 1).min())
    return {"年化": cagr, "回撤": mdd, "Calmar": cagr / abs(mdd) if mdd else np.nan}


def build_new_leg(
    df: pd.DataFrame, px: pd.DataFrame, k: int, hold: int, rank: str, slots: int = 10
):
    m = R.signal_mask(df, vol_mult=2.0, vol_base=20)
    cnt = R.trades_from_signals(df, m).groupby("dt").size()
    m = m & (df["dt"].map(cnt).fillna(0) >= k)
    s, info = R.simulate(df, px, m, hold, slots=slots, rank=rank)
    return s, info, m


def cmd_grid(df, px) -> None:
    core, w1, s1, idx, _ = load_sat1()
    core = core.reindex(core.index.intersection(pd.DatetimeIndex(df["dt"].unique())))
    rows = []
    for k in (10, 20, 50):
        for hold in (5, 10, 20):
            for rank in ("mv", "drop"):
                s, info, _ = build_new_leg(df, px, k, hold, rank)
                r_new = s.pct_change()
                for a1, a2 in (
                    (0.10, 0.10),
                    (0.05, 0.10),
                    (0.10, 0.20),
                    (0.05, 0.15),
                    (0.00, 0.10),
                ):
                    p = combine(core, w1, s1, r_new, a1, a2)
                    rows.append(
                        {
                            "K": k,
                            "持有": hold,
                            "排序": rank,
                            "①权重": a1,
                            "新腿权重": a2,
                            "交易": info["n"],
                            "单笔": info["tmean"],
                            "年化": p["年化"],
                            "回撤": p["回撤"],
                            "Calmar": p["Calmar"],
                            "预算内": a1 + a2 <= 0.201,
                        }
                    )
    g = pd.DataFrame(rows)
    g.to_csv("/tmp/combo_grid.csv", index=False)
    base = combine(core, w1, s1, pd.Series(0.0, index=core.index), 0.0, 0.0)
    print(
        f"\n核心单独：年化 {base['年化']:.2%} · 回撤 {base['回撤']:.2%} · "
        f"Calmar {base['Calmar']:.2f}\n"
    )
    print("== 预算内（①+新腿 ≤20%），Calmar 前 12 ==")
    cols = [
        "K",
        "持有",
        "排序",
        "①权重",
        "新腿权重",
        "交易",
        "单笔",
        "年化",
        "回撤",
        "Calmar",
    ]
    print(
        g[g["预算内"]]
        .sort_values("Calmar", ascending=False)
        .head(12)[cols]
        .to_string(index=False, float_format=lambda x: f"{x:.3f}")
    )
    print("\n== 压力测试：30% 权重（超出手册上限，仅供看上限） ==")
    print(
        g[(g["①权重"] + g["新腿权重"] > 0.201)]
        .sort_values("年化", ascending=False)
        .head(6)[cols]
        .to_string(index=False, float_format=lambda x: f"{x:.3f}")
    )


def cmd_ab(df, px) -> None:
    """有广度 / 无广度两条核心，各自跑几组关键配置。"""
    from pathlib import Path as _P

    cores = [
        ("有广度（b30）", _P(REPO / "refdata/core_nav_b30.parquet")),
        ("有广度+现金流（b30fcf）", _P(REPO / "refdata/core_nav_b30fcf.parquet")),
        ("无广度（nb）", _P(REPO / "refdata/core_nav_nb.parquet")),
        ("入库 core_nav", _P(REPO / "refdata/core_nav.parquet")),
    ]
    s, info, _ = build_new_leg(df, px, 20, 10, "mv")
    r_new = s.pct_change()
    close = None
    print(
        f"\n新腿（K=20/持10日/市值最小）：交易 {info['n']} · 单笔 {info['tmean']:.2%} · "
        f"自身年化 {info['ann']:.2%} · 回撤 {info['dd']:.2%}"
    )
    print(
        f"\n{'核心':<16}{'核心年化':>9}{'核心回撤':>9}"
        f"{'①5+②15':>10}{'回撤':>9}{'①10+②10':>10}{'回撤':>9}"
    )
    for label, path in cores:
        if not path.exists():
            continue
        core, w1, s1, idx, close = load_sat1(path, close)
        idx2 = core.index.intersection(pd.DatetimeIndex(df["dt"].unique()))
        core = core.reindex(idx2)
        base = combine(core, w1, s1, pd.Series(0.0, index=core.index), 0.0, 0.0)
        a = combine(core, w1, s1, r_new, 0.05, 0.15)
        b = combine(core, w1, s1, r_new, 0.10, 0.10)
        print(
            f"{label:<16}{base['年化']:>9.2%}{base['回撤']:>9.2%}"
            f"{a['年化']:>10.2%}{a['回撤']:>9.2%}"
            f"{b['年化']:>10.2%}{b['回撤']:>9.2%}"
        )


def cmd_scan() -> None:
    """读最近 40 个交易日，输出今天的信号。"""
    import duckdb

    con = duckdb.connect()
    con.execute("set threads=4")
    days = [
        r[0]
        for r in con.execute(
            f"select distinct time from read_parquet('{R.KLINE}/*/data.parquet') "
            "order by time desc limit 40"
        ).fetchall()
    ]
    paths = (
        "["
        + ",".join(
            f"'{R.KLINE}/dt={pd.Timestamp(d):%Y%m%d}/data.parquet'" for d in days
        )
        + "]"
    )
    fpaths = (
        "["
        + ",".join(f"'{R.FEAT}/dt={pd.Timestamp(d):%Y%m%d}/data.parquet'" for d in days)
        + "]"
    )
    q = f"""
    select k.symbol, k.time, k.open, k.high, k.low, k.close, k.volume, k.amount,
           f.close as adj_close, f.is_st, f.total_mv, f.industry_name
    from read_parquet({paths}) k
    join read_parquet({fpaths}) f using (symbol, time)
    where regexp_matches(k.symbol, '{R.UNIV_RE}')
    order by k.symbol, k.time
    """
    d = con.execute(q).df()
    d["dt"] = pd.to_datetime(d["time"])
    d["fac"] = (d["adj_close"] / d["close"]).fillna(1.0)
    d["a_close"] = d["close"] * d["fac"]
    d["ri"] = d.groupby("symbol").cumcount()
    g = d.groupby("symbol", sort=False)
    d["ret20"] = g["a_close"].pct_change(20)
    d["ret1"] = g["a_close"].pct_change()
    lim = np.floor(d["close"].shift(1) * 1.1 * 100 + 0.5) / 100
    d["is_lu"] = (d["close"] >= lim - 0.005) | (d["ret1"] >= R.LIMIT_UP)
    d["st"] = d["is_st"].fillna(0) > 0
    d["us"] = (d["high"] - d[["open", "close"]].max(axis=1)) / d["close"]

    last = d["dt"].max()
    today = d[d["dt"] == last].copy()
    # 2026-12-21 新触发：20日跌≥20%（用当日收盘算）+ 当日涨≥5% 非涨停
    sig = today[
        (today["ret20"] <= -0.20)
        & (today["ret1"] >= 0.05)
        & (~today["st"])
        & (~today["is_lu"])
        & (today["ri"] >= 25)
        & (today["close"] > 0)
    ].copy()
    sig_ns = sig[sig["us"] <= 0.003].copy()
    print(
        f"\n信号日 {last:%Y-%m-%d} · 全市场主板非 ST · 当日触发 {len(sig)} 只"
        f"（阈值 K=20；其中无上影线≤0.3% {len(sig_ns)} 只）"
    )
    if len(sig) == 0:
        print("今天不开仓。")
        return
    sig = sig.sort_values("total_mv")
    print("\n按市值从小到大（前 10 只）：")
    print(
        sig.head(10)[
            ["symbol", "close", "ret20", "ret1", "us", "total_mv", "industry_name"]
        ].to_string(index=False, float_format=lambda x: f"{x:.2f}")
    )
    if len(sig) < 20:
        print("\n❌ 不足 20 只，今天不动")
    else:
        print(f"\n✅ 今日开仓：买市值最小的 {min(5, len(sig))} 只（无上影线优先：{min(5, len(sig_ns))} 只）")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--grid", action="store_true")
    ap.add_argument("--ab", action="store_true")
    ap.add_argument("--scan", action="store_true")
    args = ap.parse_args()
    if args.scan:
        cmd_scan()
        return
    if not R.PANEL.exists():
        raise SystemExit(
            f"缺面板 {R.PANEL}，先跑：python scripts/research_dip_reversal.py --build"
        )
    df = R.add_features(R.load_panel())
    px, _, _ = R.market_state(df)
    if args.ab:
        cmd_ab(df, px)
    else:
        cmd_grid(df, px)


if __name__ == "__main__":
    main()
