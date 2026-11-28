#!/usr/bin/env python3
"""从 l1_factors + income 反推估值月末面板（补 `5_technical_derived/valuation` 的缺）

背景：`research_satellite.py --rebuild-panel` 依赖 quantdb
`5_technical_derived/valuation/dt=*`，而仓库里的 `data/quantdb` 没有这个数据集
（只有 1_/2_/3_/6_）。这里用现有两处把面板拼出来，让卫星②能跑。

字段口径（与原面板的差异必须知道）：

    pb              ← l1_factors.fun_pb
                      与 instrument_list.PB_MRQ 成稳定比例（约 0.85×），
                      而 pb_pos 是滚动 min/max 分位 → 常数缩放不影响结果
    total_mv        ← exp(l1_factors.fun_total_mv)
                      fun_total_mv 是**对数市值**，且顶部在约 2400 亿处被截断
                      （600036/300750 都等于 2415.9 亿）。只用于「行业内市值前 8」排序，
                      截断只会让超大市值股票之间变成并列，不影响中小盘
    net_profit_ttm  ← income.net_profit_excl_min_int_inc 最近 4 个季度之和
                      income 是**单季值**（已验证 revenue == revenue_q），
                      按 m_anntime 做点时对齐（月末只看当时已公告的）
    revenue_ttm     ← NaN（卫星②用不到，只有 industry_checklist 的旧缓存需要）

产出：refdata/val_month2_derived.parquet
     脚本优先读 val_month2.parquet（原面板），没有才用这个派生版，并打印提示。

用法：
    python scripts/build_val_panel.py
    python scripts/build_val_panel.py --out /tmp/val_month2_derived.parquet
"""
from __future__ import annotations

import argparse
import glob
import os
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parent.parent
DB = Path(os.environ.get("QM_QUANTDB_DATA_DIR", REPO / "data" / "quantdb"))
FACTORS = DB / "6_ml_datasets" / "l1_factors"
INCOME = DB / "3_financial_data" / "income"
REF = REPO / "refdata"

NP_COL = "net_profit_excl_min_int_inc"   # 单季，归母


def monthly_factor_snapshots() -> list[tuple[pd.Timestamp, str]]:
    """每月最后一个交易日的 l1_factors 文件（对齐原面板的 by_m 逻辑）。"""
    fs = sorted(glob.glob(str(FACTORS / "dt=*" / "data.parquet")))
    if not fs:
        raise SystemExit(f"缺因子面板：{FACTORS}/dt=*/data.parquet")
    by_m: dict[str, str] = {}
    for f in fs:
        by_m[Path(f).parent.name[3:9]] = f
    return [(pd.Timestamp(by_m[m].split("dt=")[-1][:8]), by_m[m]) for m in sorted(by_m)]


def load_ttm() -> pd.DataFrame:
    """每只股票每个报告期的 TTM（4 个单季之和），带公告日。"""
    files = sorted(glob.glob(str(INCOME / "*.parquet")))
    if not files:
        raise SystemExit(f"缺利润表：{INCOME}")
    rows = []
    for i, f in enumerate(files):
        sym = Path(f).stem
        cols = ["m_timetag", "m_anntime", NP_COL]
        try:
            d = pd.read_parquet(f, columns=cols)
        except Exception:                       # 缺列的老文件：跳过，不硬造
            continue
        if d.empty or d[NP_COL].notna().sum() < 4:
            continue
        d = d.copy()
        d["m_anntime"] = pd.to_datetime(d["m_anntime"], errors="coerce").astype("datetime64[ns]")
        d = d.dropna(subset=["m_anntime", "m_timetag"])
        if d.empty:
            continue
        # 同一报告期只留最后一次公告（重述），再按报告期滚 4 期
        d = d.sort_values(["m_timetag", "m_anntime"]).drop_duplicates("m_timetag", keep="last")
        d["ttm"] = d[NP_COL].rolling(4).sum()
        d = d.dropna(subset=["ttm"])
        if d.empty:
            continue
        rows.append(
            pd.DataFrame({"symbol": sym, "anntime": d["m_anntime"], "ttm": d["ttm"]})
        )
        if (i + 1) % 1000 == 0:
            print(f"  利润表 {i + 1}/{len(files)}")
    if not rows:
        raise SystemExit("利润表里没算出任何 TTM")
    out = pd.concat(rows, ignore_index=True)
    return out.sort_values(["symbol", "anntime"], kind="mergesort")


def build(out_path: Path) -> None:
    snaps = monthly_factor_snapshots()
    print(f"月度快照 {len(snaps)} 个（{snaps[0][0].date()} → {snaps[-1][0].date()}）")

    frames = []
    for dt, f in snaps:
        d = pd.read_parquet(f, columns=["symbol", "fun_pb", "fun_total_mv"])
        d["dt"] = dt
        frames.append(d)
    val = pd.concat(frames, ignore_index=True)
    val["dt"] = pd.to_datetime(val["dt"]).astype("datetime64[ns]")
    val = val.rename(columns={"fun_pb": "pb"})
    val["total_mv"] = np.exp(val["fun_total_mv"].astype("float64"))
    val = val.drop(columns=["fun_total_mv"])

    ttm = load_ttm()
    print(f"TTM 记录 {len(ttm):,} 条")

    # 点时对齐：每条快照只看 anntime <= 快照日的最后一条。
    # ttm 已按 (symbol, anntime) 排好，所以过滤后每个 symbol 的最后一行就是「当时已知的最新」。
    pieces = []
    for dt, g in val.groupby("dt", sort=True):
        known = ttm[ttm["anntime"] <= dt]
        last = known.groupby("symbol", sort=False).tail(1)[["symbol", "ttm"]]
        pieces.append(g.merge(last, on="symbol", how="left"))
    val = pd.concat(pieces, ignore_index=True).rename(columns={"ttm": "net_profit_ttm"})
    val["revenue_ttm"] = np.nan

    val = val[["symbol", "dt", "pb", "net_profit_ttm", "revenue_ttm", "total_mv"]]
    for c in ("pb", "net_profit_ttm", "revenue_ttm", "total_mv"):
        val[c] = val[c].astype("float32")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    val.to_parquet(out_path, compression="zstd")

    n = len(val)
    hi = float(val["total_mv"].max())
    tied = int((val["total_mv"] >= hi * 0.999).sum())
    print(
        f"→ {out_path}  {val.shape}  {out_path.stat().st_size / 1e6:.1f}MB\n"
        f"  TTM 覆盖 {val['net_profit_ttm'].notna().mean():.1%}"
        f" | 亏损占比 {float((val['net_profit_ttm'] < 0).mean()):.1%}"
        f" | 市值顶部并列 {tied} 行（截断在 {hi / 1e8:.0f} 亿）"
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=REF / "val_month2_derived.parquet")
    args = ap.parse_args()
    build(args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
