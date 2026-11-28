#!/usr/bin/env python3
"""卫星仓位回测：把 ①②③ 叠加到「微盘 + 全天候」核心上

核心 NAV 由 research_takeprofit.py 的 simulate() 产出（微盘 e + 广度 + 全天候记账），
已入库 refdata/core_nav.parquet，默认直接读，只有 --rebuild-core 才重算。

记账口径：
    卫星只从「真实现金」出钱，不加杠杆
    w = min(目标仓位, 当日现金占比)  ← 逐日约束，不是只在开仓日锁一次
    组合日收益 = 核心日收益 + w × (卫星日收益 − 债日收益)
    卫星买卖计交易成本（与核心同口径：买 0.11% / 卖 0.16%）

时序口径（防前视，改过一次，别再改回去）：
    月末收盘算信号 → **次一交易日收盘**建仓（比「次日开盘」保守一个交易日）
    财报只用 anntime **严格早于** 建仓日 的公告
    卫星②的收益从建仓日开始计，不再把信号当天的涨跌幅算进持仓

前置数据：
    refdata_big/close_daily_backward.parquet    python scripts/build_price_panel.py
    refdata/val_month2.parquet                  原厂面板（--rebuild-panel，需 valuation 数据集）
    refdata/val_month2_derived.parquet          派生面板（python scripts/build_val_panel.py）
                                                两张面板取其一即可，派生版缺省回退并告警
    财报                                       运行时从 3_financial_data 按需读，不再用 pkl

用法：
    python scripts/research_satellite.py                 # 三个卫星全跑
    python scripts/research_satellite.py --only 2
    python scripts/research_satellite.py --hold 60 --cap 0.30 --filter ocf,debt
    python scripts/research_satellite.py --sweep-hold     # 持有期平台
    python scripts/research_satellite.py --sweep-cap      # 仓位上限曲线

指标以脚本打印为准，别再手抄进文档（口径一改数就变）。
"""
from __future__ import annotations

import argparse
import glob
import importlib.util
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
DB = Path(os.environ.get("QM_QUANTDB_DATA_DIR", REPO / "data" / "quantdb"))
REF = REPO / "refdata"          # 入库的小文件（<15MB）
BIG = REPO / "refdata_big"      # 不入库的大面板（build_price_panel.py 重建）
TMP = Path("/tmp")

BOND = 0.042 / 243              # 债腿日收益（与手册 4.2% 一致）
BUY_COST = 0.0011               # 与 research_takeprofit 同口径
SELL_COST = 0.0016
MIN_STOCKS = 10                 # 行业至少这么多只才纳入
LIMIT_DOWN_RET = -0.095         # 「跌停」近似：不分 10cm/20cm/ST，只作触发计数

CORE_NAV = REF / "core_nav.parquet"
VAL_DB = DB / "5_technical_derived" / "valuation"


def _find(name: str, hint: str) -> Path:
    """按 refdata_big → refdata → /tmp 找缓存，找不到直接报可执行的错。"""
    for base in (BIG, REF, TMP):
        f = base / name
        if f.exists():
            return f
    raise SystemExit(f"缺 {name}\n  → {hint}")


# ---------------------------------------------------------------------------
# 面板缓存
# ---------------------------------------------------------------------------
def rebuild_panels() -> None:
    """重建 refdata/val_month2.parquet（估值月末面板）。"""
    fs = sorted(glob.glob(str(VAL_DB / "dt=*")))
    if not fs:
        raise SystemExit(
            f"缺估值快照：{VAL_DB}\n"
            "  - 这个数据集不在仓库里（data/quantdb 下只有 1_/2_/3_/6_）\n"
            "  - 要么把它同步到 QM_QUANTDB_DATA_DIR，要么把别处生成的\n"
            "    refdata/val_month2.parquet 直接提交进仓库\n"
        )
    by_m: dict[str, str] = {}
    for f in fs:
        by_m[Path(f).name[3:9]] = f          # 每月保留最后一个交易日
    rows = []
    for m in sorted(by_m):
        f = by_m[m]
        d = pd.read_parquet(
            f, columns=["symbol", "pb", "net_profit_ttm", "revenue_ttm", "total_mv"]
        )
        d["dt"] = pd.to_datetime(Path(f).name[3:11])
        rows.append(d)
    val = pd.concat(rows, ignore_index=True)
    out = REF / "val_month2.parquet"
    out.parent.mkdir(parents=True, exist_ok=True)
    val.to_parquet(out)
    print(f"估值面板 → {out}  {val.shape}")


def rebuild_core(aw_file: Path | None, overwrite: bool) -> pd.DataFrame:
    """跑 research_takeprofit 的 simulate()，拿日频 NAV（含现金）。

    缺「闲钱全天候」这条腿会静默少 1.5~2pp，所以没有 --aw-file 就直接拒绝，
    免得重建出一条和入库版本不可比的核心曲线。
    """
    aw_path = Path(aw_file) if aw_file else REF / "aw_synth.csv"
    if not aw_path.exists():
        raise SystemExit(
            f"重建核心 NAV 需要闲钱的日收益序列：{aw_path}\n"
            "  - 用 --aw-file 指定（列 dt,aw_ret 或 dt,symbol,close）\n"
            "  - 缺这条腿核心会掉 1.5~2pp，和 refdata/core_nav.parquet 不可比，故拒绝"
        )
    spec = importlib.util.spec_from_file_location("tp", HERE / "research_takeprofit.py")
    tp = importlib.util.module_from_spec(spec)
    sys.modules["tp"] = tp
    spec.loader.exec_module(tp)

    bl = tp.load_bl()
    panel = tp.ensure_cache(bl, False)
    con = bl.connect(tp.DATA_DIR)
    plan = bl.build_plan(con)
    pool = tp.build_pool(bl, panel)
    picks = tp.build_picks(pool)
    rank = tp.build_rank(pool)
    exp = tp.build_exposure(bl, con, plan)
    breadth = tp.build_breadth(con, 20)
    exp = {
        d: (min(e, 0.3) if breadth.get(int(d), 100.0) < 30.0 else e)
        for d, e in exp.items()
    }
    aw = tp.load_aw(aw_path, {})
    daily = tp.build_daily(
        con, sorted(picks.symbol.unique()), int(plan.entry_dt.min()), int(plan.exit_dt.max())
    )
    nav, _ = tp.simulate(
        plan, picks, daily, exp, tp=0.20, start=20170101, end=20261030,
        rebuy=False, rank=rank, refill=False, cost=None, aw=aw,
    )
    nav["dt"] = pd.to_datetime(nav.dt.astype(str))
    nav = nav.set_index("dt").sort_index()

    BIG.mkdir(parents=True, exist_ok=True)
    out = REF / "core_nav.parquet" if overwrite else BIG / "core_nav_rebuilt.parquet"
    nav.to_parquet(out)
    expo = pd.Series(exp, name="e").rename_axis("dt").to_frame()
    expo.to_parquet(REF / "exposure.parquet" if overwrite else BIG / "exposure_rebuilt.parquet")
    print(f"核心 NAV → {out}  {nav.shape}")

    if CORE_NAV.exists():
        old = pd.read_parquet(CORE_NAV)
        print(f"  重建年化 {_cagr(nav):.2%} vs 入库 {_cagr(old):.2%}")
    return nav


# ---------------------------------------------------------------------------
# 输入
# ---------------------------------------------------------------------------
def load_core() -> pd.DataFrame:
    if not CORE_NAV.exists():
        raise SystemExit(f"缺 {CORE_NAV}：先跑 --rebuild-core --aw-file ...")
    nav = pd.read_parquet(CORE_NAV)
    nav.index = pd.to_datetime(nav.index)
    return nav


def load_close() -> pd.DataFrame:
    p = _find(
        "close_daily_backward.parquet",
        "先跑 python scripts/build_price_panel.py（流式，约 6 分钟，峰值 1.6GB）",
    )
    close = pd.read_parquet(p)
    return close if close.index.is_monotonic_increasing else close.sort_index()


def load_index(name: str) -> pd.Series:
    d = pd.read_parquet(_find(name, "refdata 缺指数文件，见 refdata/README.md"))
    if "date" not in d.columns:          # 932365 是「日期索引 + close 列」，没有 date 列
        return d["close"].astype(float).sort_index()
    d["date"] = pd.to_datetime(d["date"])
    return d.set_index("date")["close"].sort_index()


def industry_labels() -> pd.Series:
    ins = pd.read_parquet(DB / "2_base_sector" / "instrument_detail" / "instrument_list.parquet")
    lab = ins.set_index("Symbol")["rs_hyname"].astype(str)
    cnt = lab.value_counts()
    return lab[lab.isin(cnt[cnt >= MIN_STOCKS].index)]


def _pos(s: pd.Series, w: int) -> pd.Series:
    """滚动分位（用 min/max 归一，不是严格 rank，口径沿用旧版）。"""
    mn = s.rolling(w, min_periods=int(w * 0.6)).min()
    mx = s.rolling(w, min_periods=int(w * 0.6)).max()
    return (s - mn) / (mx - mn).replace(0, np.nan)


def industry_panel_from(
    val: pd.DataFrame, lab: pd.Series, close: pd.DataFrame
) -> tuple[pd.DataFrame, pd.Series, list[str]]:
    """估值面板 + 行业标签 → 行业月度指标（pb_pos / px_pos / 净利TTM）。

    val 一定先按「行业 ≥ MIN_STOCKS 只」过滤，保证 --rebuild-panel 的候选集
    和运行期信号用的是同一个 gs（旧版两条路径不一致）。
    """
    cnt = lab.value_counts()
    keep = set(cnt[cnt >= MIN_STOCKS].index)
    val = val[val.symbol.isin(lab.index)].copy()
    val["ind"] = val.symbol.map(lab)
    val = val[val.ind.isin(keep)]
    val["pm"] = val.dt.dt.to_period("M")
    gs = (
        val.groupby(["dt", "ind"])
        .agg(pb=("pb", "median"), nps=("net_profit_ttm", "sum"))
        .reset_index()
        .sort_values(["ind", "dt"])
    )
    gs["pm"] = gs.dt.dt.to_period("M")
    gs["pb_pos"] = gs.groupby("ind")["pb"].transform(lambda s: _pos(s, 36))

    cols = [c for c in close.columns if c in lab.index and lab[c] in keep]
    mr = close[cols].resample("ME").last().pct_change(fill_method=None)
    ipx = (1 + mr.T.groupby(lab.reindex(cols)).mean().T.fillna(0)).cumprod()
    ipx.index = ipx.index.to_period("M")
    px = ipx.stack().rename("px").reset_index()
    px.columns = ["pm", "ind", "px"]
    gs = gs.merge(px, on=["pm", "ind"], how="left").sort_values(["ind", "pm"])
    gs["px_pos"] = gs.groupby("ind")["px"].transform(lambda s: _pos(s, 12))
    return gs, lab.reindex(cols), cols


def load_val() -> pd.DataFrame:
    """优先原面板；没有就用 build_val_panel.py 派生的那份（并说明差异）。"""
    try:
        p = _find(
            "val_month2.parquet",
            "跑 --rebuild-panel（需 5_technical_derived/valuation），"
            "或 python scripts/build_val_panel.py 生成派生面板",
        )
    except SystemExit:
        p = REF / "val_month2_derived.parquet"
        if not p.exists():
            raise SystemExit(
                "缺 val_month2.parquet，也没有派生面板\n"
                "  → python scripts/build_val_panel.py（约 2 分钟，产出 6.6MB）"
            ) from None
        print(
            "⚠ 用派生面板 refdata/val_month2_derived.parquet：\n"
            "  pb/市值来自 l1_factors，TTM 由 income 单季滚 4 期；\n"
            "  与原面板不是同一份数据，数字不能和文档里的历史结论逐位对比。"
        )
    return pd.read_parquet(p)


# ---------------------------------------------------------------------------
# 财报（按需读库，不再用 pickle 缓存）
# ---------------------------------------------------------------------------
BAL_COLS = (
    "tot_liab", "tot_assets", "goodwill", "tot_shrhldr_eqy_excl_min_int", "inventories",
)
CF_COLS = ("net_cash_flows_oper_act",)
_FIN: dict[str, tuple[pd.DataFrame | None, pd.DataFrame | None]] = {}


def _read_pit(sym: str, kind: str, cols: tuple[str, ...]) -> pd.DataFrame | None:
    """读一只股票的报表，按 anntime 排序；同一报告期只留最后一次公告（重述）。"""
    f = DB / "3_financial_data" / kind / f"{sym}.parquet"
    if not f.exists():
        return None
    d = pd.read_parquet(f)
    keep = [c for c in ("m_timetag", "m_anntime", *cols) if c in d.columns]
    if "m_anntime" not in keep:
        return None
    d = d[keep].copy()
    d["m_anntime"] = pd.to_datetime(d["m_anntime"], errors="coerce")
    d = d.dropna(subset=["m_anntime"])
    if "m_timetag" in d.columns:
        d = d.sort_values(["m_timetag", "m_anntime"]).drop_duplicates("m_timetag", keep="last")
    return d.sort_values("m_anntime")


def _fin(sym: str) -> tuple[pd.DataFrame | None, pd.DataFrame | None]:
    """(balance, cashflow)，算好 debt / gw / inv_yoy。按股票缓存。"""
    if sym in _FIN:
        return _FIN[sym]
    bal = _read_pit(sym, "balance", BAL_COLS)
    cf = _read_pit(sym, "cashflow", CF_COLS)
    if bal is not None:
        if {"tot_liab", "tot_assets"} <= set(bal.columns):
            bal["debt"] = bal["tot_liab"] / bal["tot_assets"].replace(0, np.nan)
        if {"goodwill", "tot_shrhldr_eqy_excl_min_int"} <= set(bal.columns):
            bal["gw"] = bal["goodwill"] / bal["tot_shrhldr_eqy_excl_min_int"].replace(0, np.nan)
        if "inventories" in bal.columns and "m_timetag" in bal.columns:
            # 同比必须按「报告期」对齐，不能按公告时间（旧版 pct_change(4) 的坑）
            yoy = bal.sort_values("m_timetag")["inventories"].pct_change(4, fill_method=None)
            bal["inv_yoy"] = yoy.reindex(bal.index)
    if cf is not None:
        cf = cf.rename(columns={"net_cash_flows_oper_act": "ocf"})
    _FIN[sym] = (bal, cf)
    return _FIN[sym]


def _ok(sym: str, when: pd.Timestamp, filters: tuple[str, ...]) -> bool:
    if not filters:
        return True
    bal, cf = _fin(sym)
    if "ocf" in filters:
        if cf is None or "ocf" not in cf.columns:
            return False
        s = cf[cf.m_anntime < when]                      # 严格早于建仓日
        if s.empty or not (float(s.iloc[-1]["ocf"]) > 0):
            return False
    for key, col, bad in (
        ("debt", "debt", lambda v: v < 0.70),
        ("gw", "gw", lambda v: v < 0.30),
        ("inv", "inv_yoy", lambda v: v < 0.20),
    ):
        if key in filters:
            if bal is None or col not in bal.columns:
                return False
            s = bal[bal.m_anntime < when]
            if s.empty or pd.isna(s.iloc[-1][col]):
                return False
            if not bad(float(s.iloc[-1][col])):
                return False
    return True


# ---------------------------------------------------------------------------
# 记账
# ---------------------------------------------------------------------------
def fund(target: pd.Series, cash: pd.Series) -> pd.Series:
    """卫星仓位逐日不超过「现金占比」= 不借钱。

    为什么必须逐日、而不是只在开仓日锁一次：核心 e 会变，现金占比从 0 到 100% 都出现过
    （<5.5% 的天数 270/2400）。只在开仓日锁，持仓期内现金消失后 w 仍按原样记账，
    等于那部分仓位由核心的股票腿出资 —— 模型里隐性加杠杆，且核心和卫星会重复计算。
    代价是现金不足时会被动减仓（现实里就是月中卖一点卫星），这个简化记在这里。
    """
    return target.clip(upper=cash)


@dataclass
class Ctx:
    nav: pd.DataFrame
    close: pd.DataFrame
    days: pd.DatetimeIndex = field(init=False)
    cash: pd.Series = field(init=False)
    lab: pd.Series | None = None
    cols: list[str] = field(default_factory=list)
    gs: pd.DataFrame | None = None
    val: pd.DataFrame | None = None
    legacy: bool = False        # True = 旧口径（信号当天建仓、零成本、逐日按现金缩仓）

    def __post_init__(self) -> None:
        self.days = pd.DatetimeIndex(self.nav.index)
        self.cash = (self.nav["cash"] / self.nav["nav"]).clip(0, 1)


def returns(close: pd.DataFrame) -> pd.DataFrame:
    """停牌按 0 收益：先 ffill 价格再算收益。

    反过来（先 pct_change 再 ffill）会把「上一次的收益率」一路复制到复牌日，
    等于把停牌期的涨跌摊平，是旧版 `R = ...pct_change().reindex().ffill()` 的坑。
    """
    return close.ffill().pct_change(fill_method=None)


# ---------------------------------------------------------------------------
# 卫星① 恐慌反弹
# ---------------------------------------------------------------------------
def sat1(
    ctx: Ctx,
    weight: float = 0.10,
    cooldown: int = 20,
    breadth_max: float = 0.15,
    limit_down: int | None = 100,
    gap_max: float | None = 0.03,
    hold: int = 7,
    weak_only: bool = True,
) -> tuple[pd.Series, pd.Series]:
    """广度 <15% 或 跌停家数 >100 → 次日收盘买创业板指，持 7 日，冷却 20 日。

    2026-11-30 定稿：持 5 日 → 7 日，并加 932365 过滤（它在自己 MA200 上方则本次不开；
    回测 27.39%，胜率 50%→79%）。次日若已涨 >gap_max 则放弃（手册 §12.2 的规则）。
    作废的信号也占冷却期（§11.6），避免连续踏空后反复试。
    """
    close = ctx.close
    ma20 = close.rolling(20).mean()
    breadth = (close > ma20).sum(axis=1) / ma20.notna().sum(axis=1)

    trig = (breadth < breadth_max).reindex(ctx.days).fillna(False)
    if limit_down is not None:
        n_ld = (returns(close) <= LIMIT_DOWN_RET).sum(axis=1).reindex(ctx.days)
        trig = trig | (n_ld > limit_down).fillna(False)

    ret = load_index("index_cyb.parquet").pct_change(fill_method=None).reindex(ctx.days).fillna(0.0)
    idx = load_index("index_932365.parquet").reindex(ctx.days).ffill()
    strong = (idx > idx.rolling(200).mean()).fillna(False)
    pos = np.zeros(len(ctx.days))
    last = -999
    skipped = 0
    for i, v in enumerate(trig.to_numpy()):
        if not v or i - last < cooldown:
            continue
        last = i                                  # 作废的信号也占冷却期
        if weak_only and bool(strong.iloc[i]):
            continue
        if gap_max and i + 1 < len(pos) and ret.iloc[i + 1] > gap_max:
            skipped += 1
            continue
        pos[i + 1:i + 1 + hold] = weight
    if skipped:
        print(f"  （①跳过 {skipped} 次：次日已涨 >{gap_max:.0%}）")
    w = pd.Series(pos, index=ctx.days)
    return w, w * ret


# ---------------------------------------------------------------------------
# 卫星② 行业击球
# ---------------------------------------------------------------------------
def sat2(
    ctx: Ctx,
    hold: int = 60,
    cap: float = 0.30,
    filters: tuple[str, ...] = ("ocf", "debt"),
    dynamic: bool = True,
) -> tuple[pd.Series, pd.Series]:
    assert ctx.gs is not None and ctx.val is not None
    R = returns(ctx.close[ctx.cols]).reindex(ctx.days).fillna(0.0)

    sig = ctx.gs[(ctx.gs.pb_pos < 0.20) & (ctx.gs.px_pos < 0.25) & (ctx.gs.nps < 0)]
    n_by_month = sig.groupby("pm").size()
    val = ctx.val

    w = np.zeros(len(ctx.days))
    ct = np.zeros(len(ctx.days))
    last: dict[str, int] = {}
    side = "left" if ctx.legacy else "right"
    for pm in sorted(sig.pm.unique()):
        # side="right"：月末收盘出信号，次一交易日建仓（旧版 left 会吃到信号当天）
        i0 = int(np.searchsorted(ctx.days.values, np.datetime64(pm.to_timestamp("M")), side=side))
        if i0 >= len(ctx.days) - hold - 5:
            continue
        n = int(n_by_month.get(pm, 1))
        unit = 0.05 * (min(6.0, 1 + 0.15 * n) if dynamic else 1.0)
        when = ctx.days[i0]
        for ind in sig[sig.pm == pm].nsmallest(2, "pb_pos").ind:
            if i0 - last.get(ind, -999) < hold:
                continue
            pool = [
                x
                for x in val[(val.pm == pm) & (val.ind == ind)].nlargest(8, "total_mv").symbol
                if x in R.columns
            ]
            st = [x for x in pool if _ok(x, when, filters)][:3]
            if not st or w[i0] + unit > cap + 1e-9:
                continue
            rr = R[st].iloc[i0:i0 + hold].mean(axis=1).to_numpy().copy()
            if not ctx.legacy:
                rr[0] -= BUY_COST      # 建仓
                rr[-1] -= SELL_COST    # 到期卖出
            w[i0:i0 + hold] += unit
            ct[i0:i0 + hold] += unit * rr
            last[ind] = i0
    return pd.Series(w, index=ctx.days), pd.Series(ct, index=ctx.days)


# ---------------------------------------------------------------------------
# 卫星③ 深跌反弹（已否决，保留用于复核）
# ---------------------------------------------------------------------------
def sat3(ctx: Ctx, weight: float = 0.10) -> tuple[pd.Series, pd.Series]:
    px = load_index("index_cyb.parquet")
    dd = (px / px.cummax() - 1).reindex(ctx.days).ffill()   # 全历史最高点，不是窗口内
    pos = (dd <= -0.50).astype(float) * weight
    ret = px.pct_change(fill_method=None).reindex(ctx.days).fillna(0.0)
    return pos, pos * ret


# ---------------------------------------------------------------------------
# 评估
# ---------------------------------------------------------------------------
def _cagr(nav: pd.DataFrame | pd.Series) -> float:
    s = nav["nav"] if isinstance(nav, pd.DataFrame) else nav
    r = s.pct_change(fill_method=None).fillna(0.0)
    eq = (1 + r).cumprod()
    return float(eq.iloc[-1] ** (243 / max(len(r), 1)) - 1)


def satellite_budget(exposure: pd.Series) -> pd.Series:
    """卫星总预算：e=1.0→0；e=0.5→10%；e=0.3/0→20%（2026-11-30 补）"""
    return pd.Series(
        np.where(exposure >= 0.999, 0.0, np.where(exposure >= 0.499, 0.10, 0.20)),
        index=exposure.index,
    )


def evaluate(
    ctx: Ctx,
    target_w: pd.Series,
    extra_r: pd.Series,
    label: str,
    enforce_budget: bool = True,
) -> dict:
    core = ctx.nav["nav"].pct_change(fill_method=None).fillna(0.0)
    w = target_w.copy()
    if enforce_budget:
        e = pd.read_parquet(REF / "exposure.parquet")["e"]
        e.index = pd.to_datetime(e.index.astype(str))
        E = e.reindex(ctx.days).ffill().bfill()
        # ★ 先受卫星预算约束（按 e 分档），再受真实现金约束
        w = w * (satellite_budget(E) / w.replace(0, np.nan)).clip(upper=1.0).fillna(1.0)
    w = fund(w, ctx.cash)
    sat = (extra_r / target_w.replace(0, np.nan)).fillna(0.0)
    port = core + w * (sat - BOND)
    eq = (1 + port).cumprod()
    yrs = len(port) / 243
    cagr = float(eq.iloc[-1] ** (1 / yrs) - 1)
    mdd = float((eq / eq.cummax() - 1).min())
    calmar = cagr / abs(mdd) if mdd else float("nan")
    print(f"{label:<40}{cagr:>9.2%}{mdd:>10.2%}{calmar:>8.2f}{w.mean():>9.2%}")
    return {"label": label, "cagr": cagr, "mdd": mdd, "calmar": calmar, "occupancy": w.mean()}


def _header() -> None:
    print(f"{'组合':<40}{'年化':>9}{'最大回撤':>9}{'Calmar':>8}{'占用':>9}")
    print("-" * 78)


def parse_only(spec: str | None) -> set[int]:
    if not spec:
        return {1, 2, 3}
    out: set[int] = set()
    for part in spec.replace("，", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if part not in {"1", "2", "3"}:
            raise SystemExit(f"--only 只能是 1/2/3（可逗号分隔），收到 {part!r}")
        out.add(int(part))
    return out or {1, 2, 3}


# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rebuild-core", action="store_true", help="重算核心 NAV（需 --aw-file）")
    ap.add_argument("--overwrite-core", action="store_true", help="重建时覆盖入库的 core_nav")
    ap.add_argument("--aw-file", type=Path, help="闲钱全天候日收益（dt,aw_ret 或 dt,symbol,close）")
    ap.add_argument("--rebuild-panel", action="store_true", help="重建 refdata/val_month2.parquet")
    ap.add_argument("--only", help="只跑某几个卫星：1 / 1,2 / 2 …")
    ap.add_argument("--hold", type=int, default=60)
    ap.add_argument("--cap", type=float, default=0.30)
    ap.add_argument("--filter", default="ocf,debt", help="ocf,debt,gw,inv；空字符串=不过滤")
    ap.add_argument("--no-dynamic", action="store_true", help="关掉按触发数加权")
    ap.add_argument("--no-limitdown", action="store_true", help="① 只按广度触发，不算跌停家数")
    ap.add_argument("--gap-max", type=float, default=0.03, help="① 次日涨幅超过它则放弃，0=关闭")
    ap.add_argument(
        "--legacy",
        action="store_true",
        help="旧口径复现（信号当天建仓 + 零成本），只用于对照",
    )
    ap.add_argument("--sweep-hold", action="store_true")
    ap.add_argument("--sweep-cap", action="store_true")
    args = ap.parse_args()

    if args.rebuild_panel:
        rebuild_panels()
        return 0

    want = parse_only(args.only)
    need2 = 2 in want or args.sweep_hold or args.sweep_cap

    nav = (
        rebuild_core(args.aw_file, args.overwrite_core)
        if args.rebuild_core
        else load_core()
    )
    ctx = Ctx(nav=nav, close=load_close(), legacy=args.legacy)
    filters = tuple(f.strip() for f in args.filter.split(",") if f.strip())
    if need2:
        val = load_val()
        ctx.lab = industry_labels()
        ctx.gs, ctx.lab, ctx.cols = industry_panel_from(val, ctx.lab, ctx.close)
        val = val[val.symbol.isin(ctx.lab.index)].copy()
        val["ind"] = val.symbol.map(ctx.lab)
        val["pm"] = val.dt.dt.to_period("M")
        ctx.val = val

    _header()
    print("（已施加卫星预算约束：e=1.0→0 / e=0.5→10% / e=0.3·0→20%）")
    if args.legacy:
        print("（--legacy：旧口径 = 信号当天建仓 + 零成本，只用于对照）")
    evaluate(
        ctx,
        pd.Series(0.0, index=ctx.days),
        pd.Series(0.0, index=ctx.days),
        "核心（微盘+广度+全天候）",
    )

    if args.sweep_hold:
        for h in (20, 30, 40, 50, 60, 70, 80, 90, 120, 243):
            w, c = sat2(ctx, hold=h, cap=args.cap, filters=filters, dynamic=not args.no_dynamic)
            evaluate(ctx, w, c, f" ② 持 {h} 日")
        return 0

    if args.sweep_cap:
        for cp in (0.10, 0.15, 0.20, 0.25, 0.30, 0.40, 0.50):
            w, c = sat2(ctx, hold=args.hold, cap=cp, filters=filters, dynamic=not args.no_dynamic)
            evaluate(ctx, w, c, f" ② 上限 {cp:.0%}")
        return 0

    if 1 in want:
        w, c = sat1(ctx, limit_down=None if args.no_limitdown else 100, gap_max=args.gap_max)
        evaluate(ctx, w, c, "+ ① 恐慌反弹 10%")
    if 2 in want:
        w, c = sat2(
            ctx, hold=args.hold, cap=args.cap, filters=filters, dynamic=not args.no_dynamic
        )
        evaluate(
            ctx, w, c,
            f"+ ② 行业击球（{args.hold}日/{args.cap:.0%}/{args.filter or '无过滤'}）",
        )
    if 3 in want:
        w, c = sat3(ctx)
        evaluate(ctx, w, c, "+ ③ 深跌反弹 10%（已否决）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
