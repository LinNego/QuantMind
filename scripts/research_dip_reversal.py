#!/usr/bin/env python3
"""个股超跌反弹研究台：20 日跌 ≥20% → 首个红盘日收盘买入。

规则（用户口径）
----------------
1. 股票池：主板（600/601/603/605 · 000/001/002/003），**非 ST**；
2. 超跌：信号日**前一交易日**的 20 日跌幅 ≤ −20%；
3. 入场：超跌后**第一根红盘**（收盘 > 昨收，且昨天不是红盘）的收盘价买入；
4. 可成交性：入场日收盘价不得处于涨停（封板买不进），剔除；
5. 持有 10 / 20 个交易日，或止损 / 止盈先到先出。

口径说明
--------
* 收益、止损止盈全部在**后复权**价格空间计算，避免送转把 −50% 当成亏损；
  涨停判定用不复权「昨收 × 1.1」与后复权 +9.8% 双口径，除权日也不会漏；
* 止损/止盈用当日最高/最低价判定：低点破止损按止损价成交（跳空低开按开盘价），
  高点破止盈按止盈价成交（跳空高开按开盘价）；同一天两者都碰到，**按止损先成交**；
* 止损/止盈**只在持有窗口内**判定，窗口外碰到不算；
* 到期日若一字跌停（收盘 ≤ −9.8%）卖不掉，顺延到下一个能卖的收盘
  （本脚本用「该股自己的第 N 个交易日」近似，停牌卖不掉，符合实际）；
* 成本：买 0.11% / 卖 0.16%（手册口径：佣金万 0.875 + 过户费万 0.1 + 印花税万 5 + 滑点 0.1%）；
* 目标日若停牌（当日无行情），按「该股自己的第 N 个交易日」顺延。

已知偏差（读结论前必看）
------------------------
QuantDB 里**没有退市股**（全部 5,577 只在 2026-10-23 仍有行情），
超跌股正是退市最密集的角落，所以这里的收益是**上界**。

用法
----
    python scripts/research_dip_reversal.py --build     # 首次建面板（约 3 分钟）
    python scripts/research_dip_reversal.py             # 主结果（事件级）
    python scripts/research_dip_reversal.py --grid      # 止损止盈网格
    python scripts/research_dip_reversal.py --port      # 组合级 + 叠加核心
    python scripts/research_dip_reversal.py --sens      # 敏感性
    python scripts/research_dip_reversal.py --all       # 全部
"""

from __future__ import annotations

import argparse
import itertools
import json
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

DB = Path("/opt/quantmind/data/quantdb")
KLINE = DB / "1_kline_data" / "daily_unadjusted"
FEAT = DB / "6_ml_datasets" / "features_daily"
PANEL = Path("/tmp/dip_panel.parquet")
REPO = Path(__file__).resolve().parent.parent
CORE_NAV = REPO / "refdata" / "core_nav.parquet"

UNIV_RE = "^(600|601|603|605|000|001|002|003)"
BUY_COST = 0.0011
SELL_COST = 0.0016
BOND = 0.042 / 243
LIMIT_UP = 0.098
COOLDOWN = 20  # 同一只票两次入场之间至少隔 20 个交易日


# ---------------------------------------------------------------------------
# 面板
# ---------------------------------------------------------------------------
def build_panel(force: bool = False) -> None:
    """按年分块 join，最后拼起来。

    整段一次 join 会吃满 6GB 内存并 spill 到磁盘（实测 >10 分钟），
    按年分块每块 5~40 秒，总耗时 3 分钟左右。
    """
    if PANEL.exists() and not force:
        print(f"面板已存在：{PANEL}（--build --force 可重建）")
        return
    parts = Path("/tmp/dip_parts")
    parts.mkdir(exist_ok=True)
    con = duckdb.connect()
    con.execute("set threads=4; set memory_limit='4GB'")
    for y in range(2016, 2027):
        out = parts / f"{y}.parquet"
        if out.exists() and not force:
            continue
        q = f"""
        copy (
          select k.symbol, k.time,
                 k.open, k.high, k.low, k.close, k.volume, k.amount,
                 f.close  as adj_close,
                 f.is_st, f.list_date, f.total_mv, f.industry_name
          from read_parquet('{KLINE}/dt={y}*/data.parquet') k
          join read_parquet('{FEAT}/dt={y}*/data.parquet') f using (symbol, time)
          where regexp_matches(k.symbol, '{UNIV_RE}')
        ) to '{out}' (format parquet, compression snappy)
        """
        con.execute(q)
        print(f"  {y} ok", flush=True)
    df = pd.concat([pd.read_parquet(f) for f in sorted(parts.glob("*.parquet"))])
    df = df.sort_values(["symbol", "time"]).reset_index(drop=True)
    df.to_parquet(PANEL, index=False, compression="snappy")
    print(f"→ {PANEL}  {df.shape}")


def load_panel() -> pd.DataFrame:
    df = pd.read_parquet(PANEL)
    df["dt"] = pd.to_datetime(df["time"])
    df = df.sort_values(["symbol", "dt"]).reset_index(drop=True)
    df["fac"] = (df["adj_close"] / df["close"]).fillna(1.0)
    df["fac"] = df["fac"].replace([np.inf, -np.inf], 1.0)
    for c in ("open", "high", "low", "close"):
        df["a_" + c] = df[c] * df["fac"]
    df["st"] = df["is_st"].fillna(0) > 0
    return df


def add_features(df: pd.DataFrame) -> pd.DataFrame:
    g = df.groupby("symbol", sort=False)
    df["ri"] = g.cumcount()
    df["ret20"] = g["a_close"].pct_change(20)
    df["ret1"] = g["a_close"].pct_change()
    df["red"] = df["ret1"] > 0
    df["first_red"] = df["red"] & (~g["red"].shift(1).fillna(False))
    lim = np.floor(df["close"].shift(1) * 1.1 * 100 + 0.5) / 100
    df["is_lu"] = (df["close"] >= lim - 0.005) | (df["ret1"] >= LIMIT_UP)
    df["drop20"] = df["ret20"].shift(1)
    # 放量：当天成交量 / 之前 N 日均量（不含当天）
    for n in (5, 20):
        base = g["volume"].transform(lambda x, n=n: x.shift(1).rolling(n).mean())
        df[f"vol_r{n}"] = df["volume"] / base
    return df


def signal_mask(
    df: pd.DataFrame,
    drop: float = -0.20,
    mode: str = "first",
    min_amount: float = 0.0,
    min_price: float = 0.0,
    drop_at_entry: bool = False,
    vol_mult: float = 0.0,
    vol_base: int = 5,
) -> pd.Series:
    m = (
        (df["drop20"] <= drop)
        & (~df["st"])
        & (~df["is_lu"])
        & (df["amount"] >= min_amount)
        & (df["ri"] >= 25)
    )
    m &= df["first_red"] if mode == "first" else df["red"]
    if drop_at_entry:
        m &= df["ret20"] <= drop
    if min_price > 0:
        m &= df["close"] >= min_price
    if vol_mult > 0:
        m &= df[f"vol_r{vol_base}"] >= vol_mult
    return m.fillna(False)


def trades_from_signals(df: pd.DataFrame, sig: pd.Series) -> pd.DataFrame:
    cols = [
        "symbol",
        "dt",
        "close",
        "a_close",
        "ret20",
        "drop20",
        "amount",
        "total_mv",
        "industry_name",
    ]
    s = df.loc[sig, cols].copy()
    s["gidx"] = np.flatnonzero(sig.to_numpy())
    return s


# ---------------------------------------------------------------------------
# 交易路径矩阵
# ---------------------------------------------------------------------------
class Paths:
    """把每笔信号之后 MAXH 天的 OHLC（后复权）摊成矩阵，供网格向量化。"""

    def __init__(
        self,
        df: pd.DataFrame,
        sig: pd.DataFrame,
        maxh: int = 80,
        stop_col: str | None = None,
    ):
        self.maxh = maxh
        sym_code = pd.factorize(df["symbol"])[0]
        n_sym = sym_code.max() + 1
        self.start = np.zeros(n_sym, dtype=np.int64)
        self.count = np.zeros(n_sym, dtype=np.int64)
        uniq, first = np.unique(sym_code, return_index=True)
        self.start[uniq] = first
        self.count[uniq] = np.bincount(sym_code)
        self.end = self.start + self.count
        self.sym_code = sym_code

        o = df["a_open"].to_numpy()
        h = df["a_high"].to_numpy()
        lo = df["a_low"].to_numpy()
        c = df["a_close"].to_numpy()
        self.entry_gidx = sig["gidx"].to_numpy()
        self.entry_px = c[self.entry_gidx]
        self.entry_low = lo[self.entry_gidx]
        self.stop_px = None
        if stop_col == "day_low":
            self.stop_px = self.entry_low.copy()
        elif stop_col == "low20":
            s_low = pd.Series(lo).groupby(sym_code).transform(
                lambda x: x.rolling(20, min_periods=20).min()
            )
            self.stop_px = s_low.to_numpy()[self.entry_gidx]
        sc = self.sym_code[self.entry_gidx]
        base_ri = df["ri"].to_numpy()[self.entry_gidx]
        last_ri = self.count[sc] - 1

        J = maxh
        idx = np.zeros((len(sc), J), dtype=np.int64)
        valid = np.zeros((len(sc), J), dtype=bool)
        for j in range(1, J + 1):
            ok = (base_ri + j) <= last_ri
            gi = np.where(ok, self.entry_gidx + j, 0)
            idx[:, j - 1] = gi
            valid[:, j - 1] = ok
        self.valid = valid
        self.O = np.where(valid, o[idx], np.nan)
        self.H = np.where(valid, h[idx], np.nan)
        self.L = np.where(valid, lo[idx], np.nan)
        self.C = np.where(valid, c[idx], np.nan)

    def run(self, hold: int, sl: float | None = None, tp: float | None = None):
        """返回 (净收益, 退出日 0-based, 原因 0到期/1止损/2止盈)。窗口外的止损止盈不算。"""
        n = len(self.entry_px)
        J = self.maxh
        hold = int(min(hold, J))
        win = np.arange(J) < hold
        big = J + 1
        rows = np.arange(n)
        exit_j = np.full(n, hold - 1, dtype=np.int64)

        if sl is not None and sl > 0:
            stop = self.entry_px * (1 - sl)
        elif self.stop_px is not None:
            stop = self.stop_px
        else:
            stop = None
        if stop is not None:
            hit = (self.L <= stop[:, None]) & win
            first = np.where(hit.any(1), hit.argmax(1), big)
            px = np.full(n, np.nan)
            ok = first < big
            px[ok] = np.where(
                self.O[rows[ok], first[ok]] <= stop[ok],
                self.O[rows[ok], first[ok]],
                stop[ok],
            )
        else:
            first = np.full(n, big)
            px = np.full(n, np.nan)
            ok = np.zeros(n, dtype=bool)

        if tp is not None and tp > 0:
            tgt = self.entry_px * (1 + tp)
            hit = (self.H >= tgt[:, None]) & win
            first_tp = np.where(hit.any(1), hit.argmax(1), big)
            px_tp = np.full(n, np.nan)
            ok_tp = first_tp < big
            px_tp[ok_tp] = np.where(
                self.O[rows[ok_tp], first_tp[ok_tp]] >= tgt[ok_tp],
                self.O[rows[ok_tp], first_tp[ok_tp]],
                tgt[ok_tp],
            )
        else:
            first_tp = np.full(n, big)
            px_tp = np.full(n, np.nan)
            ok_tp = np.zeros(n, dtype=bool)

        use_sl = ok & (first <= first_tp)  # 同日都碰到 → 按止损
        use_tp = ok_tp & (first_tp < first)
        use_hold = ~use_sl & ~use_tp

        exit_px = np.full(n, np.nan)
        exit_px[use_sl] = px[use_sl]
        exit_px[use_tp] = px_tp[use_tp]
        hold_px = self.C[rows, exit_j]
        exit_px[use_hold] = hold_px[use_hold]
        ej = np.where(use_sl, first, np.where(use_tp, first_tp, exit_j))
        reason = np.where(use_sl, 1, np.where(use_tp, 2, 0))
        raw = exit_px / self.entry_px - 1
        net = (1 + raw) * (1 - SELL_COST) / (1 + BUY_COST) - 1
        return net, ej.astype(float), reason, raw


# ---------------------------------------------------------------------------
# 市场状态
# ---------------------------------------------------------------------------
def market_state(df: pd.DataFrame):
    px = df.pivot_table(index="dt", columns="symbol", values="a_close")
    breadth = (px > px.rolling(20).mean()).mean(axis=1)
    fwd = {h: (px.shift(-h) / px - 1).mean(axis=1, skipna=True) for h in (5, 10, 20)}
    return px, breadth, fwd


def dedup(tr: pd.DataFrame, cooldown: int = 30) -> pd.DataFrame:
    """同一只票 30 个自然日内只留一条（20 个交易日 ≈ 28 个自然日）。"""
    tr = tr.sort_values(["symbol", "dt"]).copy()
    gap = tr.groupby("symbol")["dt"].diff().dt.days
    return tr[gap.fillna(999) >= cooldown].copy()


# ---------------------------------------------------------------------------
# 组合模拟
# ---------------------------------------------------------------------------
def _mtm(pos: list[dict], pxf: np.ndarray, i: int) -> float:
    """按第 i 个交易日的收盘价（后复权）标记当前持仓市值。"""
    return sum(q["size"] * pxf[i, q["col"]] / q["px0"] for q in pos)


def simulate(
    df: pd.DataFrame,
    px: pd.DataFrame,
    sig: pd.Series,
    hold: int,
    sl=None,
    tp=None,
    slots: int = 10,
    rank: str = "drop",
) -> tuple:
    """10 个仓位、等权、现金吃债息的卫星账户；逐日按收盘标记市值。"""
    tr = trades_from_signals(df, sig)
    if tr.empty:
        return None, {}
    p = Paths(df, tr)
    net, ej, reason, raw = p.run(hold, sl, tp)
    t = tr.assign(net=net, ej=ej, reason=reason)
    t = t[np.isfinite(t.net)].copy()
    dates = pd.DatetimeIndex(np.sort(df["dt"].unique()))
    t["i0"] = dates.get_indexer(pd.DatetimeIndex(t["dt"]))
    gi = np.minimum(
        t["gidx"].to_numpy() + t["ej"].to_numpy().astype(int) + 1, len(df) - 1
    )
    t["i1"] = dates.get_indexer(pd.DatetimeIndex(df["dt"].to_numpy()[gi]))
    if rank == "drop":
        key = t.drop20
    elif rank == "shallow":
        key = -t.drop20
    elif rank == "mv":
        key = t.total_mv
    else:
        key = pd.Series(np.random.default_rng(7).random(len(t)), index=t.index)
    t["key"] = key
    t = t.sort_values(["i0", "key"]).reset_index(drop=True)

    pxf = px.ffill().to_numpy()
    col = {s: i for i, s in enumerate(px.columns)}
    by_day: dict = {}
    for r in t.itertuples(index=False):
        by_day.setdefault(r.i0, []).append(r)

    cash = 1e5
    pos: list[dict] = []
    last: dict[str, int] = {}
    eq: list[float] = []
    taken: list[float] = []

    for i in range(len(dates)):
        keep = []
        for q in pos:
            if q["i1"] <= i:
                cash += q["size"] * (1 + q["net"])
                last[q["symbol"]] = i
            else:
                keep.append(q)
        pos = keep
        cash *= 1 + BOND

        for r in by_day.get(i, []):
            if len(pos) >= slots:
                break
            if r.symbol in last and i - last[r.symbol] < COOLDOWN:
                continue
            size = min((cash + _mtm(pos, pxf, i)) / slots, cash)
            if size < 1000:
                continue
            cash -= size
            pos.append(
                {
                    "symbol": r.symbol,
                    "size": size,
                    "net": r.net,
                    "i1": r.i1,
                    "col": col[r.symbol],
                    "px0": r.a_close,
                }
            )
            taken.append(r.net)
        eq.append(cash + _mtm(pos, pxf, i))

    s = pd.Series(eq, index=dates)
    r = s.pct_change().dropna()
    yrs = len(r) / 243
    ann = (s.iloc[-1] / s.iloc[0]) ** (1 / yrs) - 1
    dd = (s / s.cummax() - 1).min()
    return s, {
        "n": len(taken),
        "tmean": float(np.mean(taken)) if taken else np.nan,
        "ann": float(ann),
        "dd": float(dd),
        "calmar": float(ann / abs(dd)),
    }


def overlay(sleeve: pd.Series, w: float) -> dict:
    """把卫星按总资产 w 叠加到核心 NAV：核心 + w ×（卫星 − 债）。"""
    core = pd.read_parquet(CORE_NAV)["nav"]
    rs = sleeve.pct_change().reindex(core.index).fillna(0)
    rc = core.pct_change().fillna(0)
    comb = (rc + w * (rs - BOND)).dropna()
    nav = (1 + comb).cumprod()
    yrs = len(comb) / 243
    ann = nav.iloc[-1] ** (1 / yrs) - 1
    dd = (nav / nav.cummax() - 1).min()
    return {"ann": float(ann), "dd": float(dd), "calmar": float(ann / abs(dd))}


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------
def pct(x: float) -> str:
    return f"{x:6.2%}"


def sec(title: str) -> None:
    print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")


def event_table(df, tr, p, fwd, label, hold, sl=None, tp=None):
    net, ej, reason, raw = p.run(hold, sl, tp)
    bm = fwd[hold].reindex(pd.DatetimeIndex(tr["dt"])).to_numpy()
    ex = raw - bm
    return {
        "配置": label,
        "n": int(np.isfinite(net).sum()),
        "净均值": float(np.nanmean(net)),
        "中位": float(np.nanmedian(net)),
        "胜率": float(np.nanmean(net > 0)),
        "超额": float(np.nanmean(ex)),
        "超额中位": float(np.nanmedian(ex)),
        "平均持有": float(np.nanmean(ej) + 1),
        "止损率": float(np.mean(reason == 1)),
        "止盈率": float(np.mean(reason == 2)),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--build", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--grid", action="store_true")
    ap.add_argument("--port", action="store_true")
    ap.add_argument("--sens", action="store_true")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--json", default="")
    args = ap.parse_args()
    allm = args.all

    if args.build:
        build_panel(force=args.force)

    df = add_features(load_panel())
    px, breadth, fwd = market_state(df)
    base = signal_mask(df)
    raw_first = ((df.drop20 <= -0.20) & (~df.st) & (df.ri >= 25) & df.first_red).fillna(
        False
    )
    tr_all = trades_from_signals(df, base)
    out: dict = {}

    sec("1. 口径与信号量")
    print(
        f"面板 {df['symbol'].nunique()} 只主板股 · {df['dt'].min():%Y-%m-%d} ~ {df['dt'].max():%Y-%m-%d}"
        f" · 交易日 {df['dt'].nunique()}"
    )
    print(
        f"首个红盘日（未剔涨停）{int(raw_first.sum())} 笔 → 剔除涨停后 {len(tr_all)} 笔"
        f"（踢掉 {int(raw_first.sum()) - len(tr_all)} 笔，{1 - len(tr_all) / raw_first.sum():.1%}）"
    )
    print(
        f"平均每交易日 {len(tr_all) / df['dt'].nunique():.1f} 笔；有信号的交易日 "
        f"{tr_all['dt'].nunique()} 天（{tr_all['dt'].nunique() / df['dt'].nunique():.1%}）"
    )
    by_year = tr_all["dt"].dt.year.value_counts().sort_index()
    print("按年：" + " · ".join(f"{y} {c}" for y, c in by_year.items()))
    q = tr_all.groupby("dt").size()
    print(
        f"单日信号数：中位 {q.median():.0f} · 95分位 {q.quantile(0.95):.0f} · 最大 {q.max()}"
    )
    out["signals"] = {
        "total": len(tr_all),
        "by_year": {str(k): int(v) for k, v in by_year.items()},
    }

    tr_dd = dedup(tr_all)
    p_all = Paths(df, tr_dd)

    sec("2. 事件级：持有期（同一只票 30 自然日内只算一次）")
    rows = [event_table(df, tr_dd, p_all, fwd, f"持有 {h} 日", h) for h in (5, 10, 20)]
    print(pd.DataFrame(rows).to_string(index=False, float_format=lambda x: f"{x:6.3f}"))
    out["event_hold"] = rows

    sec("3. 事件级：按信号日市场广度分档")
    rows = []
    t = tr_dd.copy()
    t["breadth"] = breadth.reindex(pd.DatetimeIndex(t["dt"])).to_numpy()
    t["bb"] = pd.cut(t["breadth"], [0, 0.10, 0.15, 0.30, 0.50, 1.0])
    sets = {k: t[t.bb == k] for k in t.bb.cat.categories}
    sets["全部"] = t
    for h in (10, 20):
        pp = {k: Paths(df, v) for k, v in sets.items()}
        for k, v in sets.items():
            if len(v) == 0:
                continue
            rows.append(event_table(df, v, pp[k], fwd, f"h{h} 广度{k}", h))
    print(pd.DataFrame(rows).to_string(index=False, float_format=lambda x: f"{x:6.3f}"))
    out["event_breadth"] = rows

    # 3b 按「当天有多少只票同时满足」分档——这条规则的真正含义在这一张表里
    net10, _, _, raw10 = p_all.run(10)
    tt = t.copy()
    tt["net"] = net10
    tt["ex"] = raw10 - fwd[10].reindex(pd.DatetimeIndex(tt["dt"])).to_numpy()
    tt = tt.join(tr_all.groupby("dt").size().rename("day_n"), on="dt")
    tt["bucket"] = pd.cut(
        tt.day_n,
        [0, 5, 20, 100, 300, 2000],
        labels=["1~5 只", "6~20 只", "21~100 只", "101~300 只", ">300 只"],
    )
    g = tt.groupby("bucket", observed=True).agg(
        n=("net", "size"),
        净均值=("net", "mean"),
        中位=("net", "median"),
        胜率=("net", lambda x: (x > 0).mean()),
        超额=("ex", "mean"),
    )
    print("\n按「当日信号数」分档（持有 10 日）：")
    print(g.to_string(float_format=lambda x: f"{x:6.3f}"))
    out["event_density"] = g.reset_index().to_dict("records")
    m = pd.Series(tt.ex).groupby(tt["dt"].dt.to_period("M").to_numpy()).mean()
    print(
        f"月度聚类：月均超额 {m.mean():.2%} · t {m.mean() / (m.std(ddof=1) / np.sqrt(len(m))):.2f}"
        f" · 月胜率 {(m > 0).mean():.1%} · {len(m)} 个月"
    )

    if allm or args.grid:
        sec("4. 事件级：止损/止盈网格（广度<15% 子样本）")
        sub = t[t.breadth < 0.15]
        ps = Paths(df, sub)
        rows = []
        for h, sl, tp in itertools.product(
            (5, 10, 20), (None, 0.05, 0.08, 0.10), (None, 0.10, 0.15, 0.20)
        ):
            rows.append(
                event_table(df, sub, ps, fwd, "", h, sl, tp)
                | {"h": h, "sl": sl, "tp": tp}
            )
        g = pd.DataFrame(rows)
        out["event_grid"] = rows
        for h in (10, 20):
            print(f"\n持有 {h} 日 · 净均值（行=止损，列=止盈；NaN=不设）")
            print(
                g[g.h == h]
                .pivot_table(index="sl", columns="tp", values="净均值")
                .to_string(float_format=lambda x: f"{x:.2%}")
            )
            print(f"持有 {h} 日 · 胜率")
            print(
                g[g.h == h]
                .pivot_table(index="sl", columns="tp", values="胜率")
                .to_string(float_format=lambda x: f"{x:.1%}")
            )
        print("\n持有 10 日无止损：不同止盈")
        print(
            g[(g.h == 10) & (g.sl.isna())][
                ["tp", "净均值", "中位", "胜率", "止盈率", "平均持有"]
            ].to_string(index=False, float_format=lambda x: f"{x:.3f}")
        )
        print("\n持有 10 日无止盈：不同止损")
        print(
            g[(g.h == 10) & (g.tp.isna())][
                ["sl", "净均值", "中位", "胜率", "止损率", "平均持有"]
            ].to_string(index=False, float_format=lambda x: f"{x:.3f}")
        )

    if allm or args.port:
        sec("5. 组合级：10 个仓位、2 万卫星账户（逐日盯市，含债息）")
        cfgs = {
            "全部信号 · hold10 · 最超跌优先": (base, 10, None, None, "drop"),
            "全部信号 · hold10 · 最小市值优先": (base, 10, None, None, "mv"),
            "全部信号 · hold20": (base, 20, None, None, "drop"),
            "广度<15% · hold10 · 最超跌": (
                base & df.dt.map(breadth < 0.15).fillna(False),
                10,
                None,
                None,
                "drop",
            ),
            "广度<15% · hold10 · 跌得最少": (
                base & df.dt.map(breadth < 0.15).fillna(False),
                10,
                None,
                None,
                "shallow",
            ),
            "广度<15% · hold10 · 最小市值": (
                base & df.dt.map(breadth < 0.15).fillna(False),
                10,
                None,
                None,
                "mv",
            ),
            "广度<15% · hold20 · 最小市值": (
                base & df.dt.map(breadth < 0.15).fillna(False),
                20,
                None,
                None,
                "mv",
            ),
            "广度<15% · hold10 · 止损8%": (
                base & df.dt.map(breadth < 0.15).fillna(False),
                10,
                0.08,
                None,
                "mv",
            ),
            "广度<15% · hold10 · 止盈20%": (
                base & df.dt.map(breadth < 0.15).fillna(False),
                10,
                None,
                0.20,
                "mv",
            ),
            "广度<10% · hold10 · 最小市值": (
                base & df.dt.map(breadth < 0.10).fillna(False),
                10,
                None,
                None,
                "mv",
            ),
            "广度<10% · hold20 · 最小市值": (
                base & df.dt.map(breadth < 0.10).fillna(False),
                20,
                None,
                None,
                "mv",
            ),
        }
        rows = []
        for name, (m, h, sl, tp, rk) in cfgs.items():
            s, info = simulate(df, px, m, h, sl, tp, rank=rk)
            if s is None:
                continue
            o10, o20 = overlay(s, 0.10), overlay(s, 0.20)
            rows.append(
                {
                    "配置": name,
                    "交易": info["n"],
                    "单笔": info["tmean"],
                    "年化": info["ann"],
                    "回撤": info["dd"],
                    "Calmar": info["calmar"],
                    "叠加10_年化": o10["ann"],
                    "叠加10_回撤": o10["dd"],
                    "叠加20_年化": o20["ann"],
                    "叠加20_回撤": o20["dd"],
                }
            )
            print(f"  {name}")
        g = pd.DataFrame(rows)
        print(g.to_string(index=False, float_format=lambda x: f"{x:.3f}"))
        out["portfolio"] = rows
        core = pd.read_parquet(CORE_NAV)["nav"]
        rc = core.pct_change().dropna()
        nav = core / core.iloc[0]
        yrs = len(rc) / 243
        ann = nav.iloc[-1] ** (1 / yrs) - 1
        dd = (nav / nav.cummax() - 1).min()
        print(
            f"\n核心（微盘 e+广度+80/20）单独：年化 {ann:.2%} · 回撤 {dd:.2%} · Calmar {ann / abs(dd):.2f}"
        )

    if allm or args.sens:
        sec("6. 敏感性（事件级 · 持有 10 日 · 去重）")
        rows = []
        for label, m in [
            ("基准：20日跌20% + 首个红盘", signal_mask(df)),
            ("任意红盘日（非首个）", signal_mask(df, mode="any")),
            ("信号日当天也仍跌≥20%", signal_mask(df, drop_at_entry=True)),
            ("跌≥15%", signal_mask(df, drop=-0.15)),
            ("跌≥25%", signal_mask(df, drop=-0.25)),
            ("跌≥30%", signal_mask(df, drop=-0.30)),
            ("剔除成交额<2000万", signal_mask(df, min_amount=2000)),
            ("剔除股价<2元", signal_mask(df, min_price=2.0)),
        ]:
            tt = dedup(trades_from_signals(df, m))
            pp = Paths(df, tt)
            rows.append(event_table(df, tt, pp, fwd, label, 10))
        print(
            pd.DataFrame(rows)[
                ["配置", "n", "净均值", "中位", "胜率", "超额"]
            ].to_string(index=False, float_format=lambda x: f"{x:.3f}")
        )
        out["sens"] = rows

    if args.json:
        Path(args.json).write_text(
            json.dumps(out, ensure_ascii=False, indent=2, default=str)
        )
        print(f"\n→ {args.json}")


if __name__ == "__main__":
    main()
