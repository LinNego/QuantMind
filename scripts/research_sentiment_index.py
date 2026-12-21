#!/usr/bin/env python3
"""市场情绪指标检验：涨停/跌停、连板高度、打板溢价、涨跌比、量能。

问题：这些情绪指标对后面 20 个交易日的等权主板收益有没有预测力？
（如果连"情绪"都只是广度的另一个说法，就没必要单独立策略。）

用法
----
    python scripts/research_sentiment_index.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import research_dip_reversal as R  # noqa: E402


def build_sentiment(df: pd.DataFrame) -> pd.DataFrame:
    """日频市场情绪表：涨停/跌停/连板/打板溢价/量能/中位涨幅 + 复合情绪。"""
    df = df[~df["st"]].copy()
    df["ret1"] = df.groupby("symbol")["a_close"].pct_change()
    df["is_lu"] = (df["ret1"] >= 0.098).fillna(False)
    df["is_ld"] = (df["ret1"] <= -0.098).fillna(False)

    block = (~df["is_lu"]).groupby(df["symbol"]).cumsum()
    df["lu_run"] = df["is_lu"].astype(int).groupby(block).cumsum()

    d = df.groupby("dt").agg(
        n=("ret1", "size"),
        up=("ret1", lambda x: (x > 0).mean()),
        med=("ret1", "median"),
        lu=("is_lu", "sum"),
        ld=("is_ld", "sum"),
        height=("lu_run", "max"),
        amount=("amount", "sum"),
    )
    prev_lu = df.groupby("symbol")["is_lu"].shift(1).fillna(False)
    df["prev_lu"] = prev_lu
    prem = df[df["prev_lu"]].groupby("dt")["ret1"].mean().reindex(d.index)
    d["premium"] = prem
    d["amount_ratio"] = d["amount"] / d["amount"].rolling(20).mean()
    d["lu_ratio"] = d["lu"] / d["n"]
    d["ld_ratio"] = d["ld"] / d["n"]
    d["mkt"] = df.groupby("dt")["ret1"].mean()

    cols = {
        "涨跌比": "up",
        "涨停占比": "lu_ratio",
        "跌停占比(反向)": "ld_ratio",
        "连板高度": "height",
        "打板溢价": "premium",
        "量能比": "amount_ratio",
        "中位涨幅": "med",
    }
    for name, c in cols.items():
        x = d[c].astype(float)
        d[f"z_{name}"] = (x - x.rolling(60, min_periods=20).mean()) / (
            x.rolling(60, min_periods=20).std() + 1e-9
        )
    d["composite"] = d[[f"z_{n}" for n in cols]].mean(axis=1)
    return d


def main() -> None:
    df = R.add_features(R.load_panel())
    d = build_sentiment(df)
    d["fwd20"] = (
        (1 + d["mkt"]).rolling(20).apply(np.prod, raw=True).shift(-20) - 1
    )
    d["fwd5"] = (1 + d["mkt"]).rolling(5).apply(np.prod, raw=True).shift(-5) - 1
    cols = {
        "涨跌比": "up",
        "涨停占比": "lu_ratio",
        "跌停占比(反向)": "ld_ratio",
        "连板高度": "height",
        "打板溢价": "premium",
        "量能比": "amount_ratio",
        "中位涨幅": "med",
    }
    print(f"交易日 {len(d)} · {d.index[0]:%Y-%m-%d} ~ {d.index[-1]:%Y-%m-%d}")
    print("\n[单项预测力] 指标 vs 未来20日收益（IC / 分5档的20日均值）")
    for name, c in cols.items():
        x = d[c].astype(float)
        ic = x.corr(d["fwd20"], method="spearman")
        q = pd.qcut(x, 5, labels=False, duplicates="drop")
        spread = d.groupby(q)["fwd20"].mean()
        print(f"  {name:<12} IC={ic:+.3f}  分档 {spread.min():+.2%} ~ {spread.max():+.2%}  "
              f"Q1={spread.iloc[0]:+.2%} Q5={spread.iloc[-1]:+.2%}")
    ic = d["composite"].corr(d["fwd20"], method="spearman")
    q = pd.qcut(d["composite"], 5, labels=False)
    spread = d.groupby(q)["fwd20"].mean()
    print(f"\n[复合情绪] IC={ic:+.3f}")
    print("  未来20日等权收益（按情绪分5档）：" + " · ".join(
        f"Q{k + 1} {v:+.2%}" for k, v in spread.items()))

    print("\n[极端情绪] 未来5/20日收益")
    for lab, mask in [
        ("情绪最高 10%（过热）", d["composite"] >= d["composite"].quantile(0.9)),
        ("情绪最高 20%", d["composite"] >= d["composite"].quantile(0.8)),
        ("情绪最低 20%（冰点）", d["composite"] <= d["composite"].quantile(0.2)),
        ("情绪最低 10%", d["composite"] <= d["composite"].quantile(0.1)),
        ("全样本", pd.Series(True, index=d.index)),
    ]:
        x = d[mask]
        print(f"  {lab:<20} n={len(x):4d}  20日均值 {x['fwd20'].mean():+6.2%}  "
              f"中位 {x['fwd20'].median():+6.2%}  胜率 {(x['fwd20'] > 0).mean():5.1%}  "
              f"5日均值 {x['fwd5'].mean():+6.2%}")

    print("\n[和广度的相关性]")
    breadth = (
        df.assign(above=(df["a_close"] > df.groupby("symbol")["a_close"].transform(
            lambda x: x.rolling(20).mean())).astype(float))
        .groupby("dt")["above"].mean()
    )
    print(f"  情绪复合 vs 广度 相关(日) = {d['composite'].corr(breadth):.2f}")

    # 情绪极值 + 广度 的组合
    d["breadth"] = breadth.reindex(d.index)
    print("\n[情绪 × 广度] 未来20日均值")
    d["b_hi"] = d["breadth"] > 0.5
    d["s_hi"] = d["composite"] > 0
    print(d.groupby(["b_hi", "s_hi"])["fwd20"].agg(["size", "mean", "median"]).to_string(
        float_format=lambda x: f"{x:.2%}"))


if __name__ == "__main__":
    main()
