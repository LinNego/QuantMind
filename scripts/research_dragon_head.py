#!/usr/bin/env python3
"""龙头战法的日频代理检验：连板高度 / 板块效应 / 炸板弱转强，对次日有没预测力。

口径
----
* 池：主板非 ST（600/601/603/605 · 000/001/002/003），上市 ≥120 天；
* 涨停：不复权 close >= round(昨收 × 1.1, 2) - 0.005（主板 10%）；
* 炸板：最高价触及涨停价但收盘没封住；
* 连板数：连续涨停天数；空间板 = 当日全市场最大连板；
* 板块涨停家数：同行业（industry_name）当日涨停只数；
* 买入假设：**涨停日收盘价买入**（打板排队，乐观假设；一字板见下注）；
* 卖出：次日收盘 / 次日开盘（T+1）/ 第 5 日收盘；
* 剔除：一字板（open==high==low==close==涨停价）另算，因为买不进。

用法
----
    python scripts/research_dragon_head.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import research_dip_reversal as R  # noqa: E402


def main() -> None:
    df = R.load_panel()
    df = df[~df["st"]].copy()
    df = df.sort_values(["symbol", "dt"]).reset_index(drop=True)
    g = df.groupby("symbol", sort=False)

    # 上市天数
    ld = pd.to_datetime(df["list_date"], format="%Y%m%d", errors="coerce")
    df["age"] = (df["dt"] - ld).dt.days
    df = df[df["age"] >= 120].copy()
    df = df.sort_values(["symbol", "dt"]).reset_index(drop=True)
    g = df.groupby("symbol", sort=False)

    prev_close = g["close"].shift(1)
    lim = np.floor(prev_close * 1.1 * 100 + 0.5) / 100
    df["lu"] = df["close"] >= lim - 0.005
    df["touched"] = df["high"] >= lim - 0.005
    df["zhaban"] = df["touched"] & (~df["lu"])
    df["yizi"] = df["lu"] & (df["high"] <= df["low"] + 1e-9)

    block = (~df["lu"]).groupby(df["symbol"]).cumsum()
    df["lb"] = df["lu"].astype(int).groupby([df["symbol"], block]).cumsum()

    # 板块涨停家数
    lu_day = df[df["lu"]].groupby(["dt", "industry_name"]).size().rename("sector_lu")
    df = df.join(lu_day, on=["dt", "industry_name"]).fillna({"sector_lu": 0})
    # 当日空间板
    day_max = df.groupby("dt")["lb"].transform("max")
    df["is_space"] = df["lu"] & (df["lb"] == day_max)

    # 未来收益（后复权）
    df["ret_next_close"] = g["a_close"].shift(-1) / df["a_close"] - 1
    df["ret_next_open"] = g["a_open"].shift(-1) / df["a_close"] - 1
    df["ret_5"] = g["a_close"].shift(-5) / df["a_close"] - 1
    df["next_lu"] = g["lu"].shift(-1).fillna(False)
    # 基线：当日全市场主板等权次日收益
    mkt_next = df.groupby("dt")["ret_next_close"].transform("mean")
    df["excess_next"] = df["ret_next_close"] - mkt_next

    lu_rows = df[df["lu"] & df["ret_next_close"].notna()].copy()
    print(
        f"面板 {df['symbol'].nunique()} 只 · {df['dt'].min():%Y-%m-%d} ~ {df['dt'].max():%Y-%m-%d}"
    )
    print(
        f"涨停样本 {len(lu_rows)} 笔（其中一字板 {int(lu_rows['yizi'].sum())} 笔，"
        f"剔一字板后 {int((~lu_rows['yizi']).sum())} 笔）\n"
    )

    def show(label: str, x: pd.DataFrame) -> None:
        if len(x) == 0:
            return
        print(
            f"  {label:<22} n={len(x):5d} 次日开 {x['ret_next_open'].mean():+6.2%} "
            f"次日收 {x['ret_next_close'].mean():+6.2%} 中位 {x['ret_next_close'].median():+6.2%} "
            f"胜率 {(x['ret_next_close'] > 0).mean():5.1%} 次日涨停率 {x['next_lu'].mean():5.1%} "
            f"T+5 {x['ret_5'].mean():+6.2%} 超额 {x['excess_next'].mean():+6.2%}"
        )

    x0 = lu_rows[~lu_rows["yizi"]]
    print("[一、连板高度]（涨停日收盘买入，剔除一字板）")
    for lab, m in [
        ("首板", x0["lb"] == 1),
        ("2 板", x0["lb"] == 2),
        ("3 板", x0["lb"] == 3),
        ("4 板+", x0["lb"] >= 4),
        ("空间板（最高板）", x0["is_space"]),
    ]:
        show(lab, x0[m])

    print("\n[二、板块效应：同行业当日涨停家数]（剔除一字板）")
    for lab, m in [
        ("1~2 家", x0["sector_lu"] <= 2),
        ("3~5 家", x0["sector_lu"].between(3, 5)),
        ("6 家+", x0["sector_lu"] >= 6),
    ]:
        show(lab, x0[m])

    print("\n[三、连板 × 板块]（剔除一字板）")
    show("首板+板块<3家", x0[(x0["lb"] == 1) & (x0["sector_lu"] < 3)])
    show("首板+板块≥3家", x0[(x0["lb"] == 1) & (x0["sector_lu"] >= 3)])
    show("连板+板块≥3家", x0[(x0["lb"] >= 2) & (x0["sector_lu"] >= 3)])
    show("空间板+板块≥3家", x0[x0["is_space"] & (x0["sector_lu"] >= 3)])

    print("\n[四、弱转强：昨日炸板 / 断板，今日涨停]")
    prev = df.groupby("symbol")[["zhaban", "lu", "lb", "ret_next_close"]].shift(1)
    df["prev_zhaban"] = prev["zhaban"].fillna(False).astype(bool)
    df["prev_lu"] = prev["lu"].fillna(False).astype(bool)
    df["prev_lb"] = prev["lb"].fillna(0)
    today_lu = df[df["lu"] & df["ret_next_close"].notna() & (~df["yizi"])].copy()
    show("今日涨停·昨日炸板", today_lu[today_lu["prev_zhaban"]])
    show(
        "今日涨停·昨日断板",
        today_lu[
            today_lu["prev_lu"] & (today_lu["prev_lb"] >= 1) & (today_lu["lb"] == 1)
        ],
    )
    show("今日涨停·其它", today_lu[~today_lu["prev_zhaban"]])
    print("\n  昨日炸板 → 今日再涨停的比例：")
    zb = df[df["prev_zhaban"] & df["ret_next_close"].notna()]
    print(
        f"    n={len(zb)} 今日涨停率 {zb['lu'].mean():.1%} "
        f"今日收盘均值 {zb['ret_next_close'].mean():+.2%}"
    )

    print("\n[五、炸板股次日表现（不涨停）]")
    show(
        "昨日炸板→今日（按今日收盘买）",
        df[df["prev_zhaban"] & (~df["lu"]) & df["ret_next_close"].notna()],
    )

    print("\n[六、一字板对照]（买不进）")
    show("一字板", lu_rows[lu_rows["yizi"]])

    # ------------------------------------------------------------------
    # 八、买得进去吗：次日开盘买 / 开板回封 / 封死
    # ------------------------------------------------------------------
    df["lim"] = lim
    df["lim_next"] = np.floor(df["close"] * 1.1 * 100 + 0.5) / 100
    df["next_open_raw"] = g["open"].shift(-1)
    df["next_open_lu"] = df["next_open_raw"] >= df["lim_next"] - 0.005
    df["sealed_all_day"] = df["lu"] & (df["low"] >= lim - 0.005)
    df["reopen"] = df["lu"] & (df["low"] < lim - 0.005)
    df["ret_open_to_close"] = g["a_close"].shift(-1) / g["a_open"].shift(-1) - 1
    df["ret_open_to_c2"] = g["a_close"].shift(-2) / g["a_open"].shift(-1) - 1
    df["ret_open_to_c5"] = g["a_close"].shift(-5) / g["a_open"].shift(-1) - 1
    df["gap_open"] = df["a_open"].shift(-1) / df["a_close"] - 1

    print("\n[八、买得进去吗] 涨停日之后，次日开盘才买")
    lu2 = df[df["lu"] & df["ret_next_close"].notna()].copy()

    def show2(label: str, x: pd.DataFrame) -> None:
        if len(x) == 0:
            return
        print(
            f"  {label:<24} n={len(x):5d} 隔夜跳空 {x['gap_open'].mean():+6.2%} "
            f"开→收 {x['ret_open_to_close'].mean():+6.2%} "
            f"胜率 {(x['ret_open_to_close'] > 0).mean():5.1%} "
            f"开→T+2 {x['ret_open_to_c2'].mean():+6.2%} "
            f"开→T+5 {x['ret_open_to_c5'].mean():+6.2%}"
        )

    x = lu2[(~lu2["yizi"]) & (~lu2["next_open_lu"])]
    print(
        f"  次日开盘涨停（买不进）: {int((lu2['next_open_lu'] & ~lu2['yizi']).sum())} / {int((~lu2['yizi']).sum())} = "
        f"{lu2.loc[~lu2['yizi'], 'next_open_lu'].mean():.1%}"
    )
    show2("全部·次日非涨停开盘", x)
    show2("首板", x[x["lb"] == 1])
    show2("2 板", x[x["lb"] == 2])
    show2("3 板+", x[x["lb"] >= 3])
    show2("空间板", x[x["is_space"]])
    show2("空间板+板块≥3", x[x["is_space"] & (x["sector_lu"] >= 3)])

    print("\n[九、封死 vs 开板回封]（涨停日收盘买，次日收盘卖）")
    show("封死一整天", lu2[lu2["sealed_all_day"] & (~lu2["yizi"])])
    show("开板回封", lu2[lu2["reopen"] & (~lu2["yizi"])])
    zb = df[df["zhaban"] & df["ret_next_close"].notna()].copy()
    if len(zb):
        zb["ret_next_open"] = zb["ret_next_open"]
        print(
            f"  炸板(收盘没封)          n={len(zb):5d} 次日开 {zb['ret_next_open'].mean():+6.2%} "
            f"次日收 {zb['ret_next_close'].mean():+6.2%} 中位 {zb['ret_next_close'].median():+6.2%} "
            f"胜率 {(zb['ret_next_close'] > 0).mean():5.1%} "
            f"次日涨停率 {zb['next_lu'].mean():5.1%}"
        )

    # ------------------------------------------------------------------
    # 十、买得进的替代：断板 / 回调日 收盘买
    # ------------------------------------------------------------------
    print("\n[十、买得进吗·替代] 断板日 / 回调日 收盘买")
    df["ret1"] = df["a_close"] / g["a_close"].shift(1) - 1
    df["prev_lu2"] = g["lu"].shift(1).fillna(False).astype(bool)
    df["prev_lb2"] = g["lb"].shift(1).fillna(0)
    duan = df[df["prev_lu2"] & (~df["lu"]) & df["ret_next_close"].notna()].copy()

    def show3(label: str, x: pd.DataFrame) -> None:
        if len(x) == 0:
            return
        print(
            f"  {label:<24} n={len(x):5d} 次日收 {x['ret_next_close'].mean():+6.2%} "
            f"中位 {x['ret_next_close'].median():+6.2%} 胜率 {(x['ret_next_close'] > 0).mean():5.1%} "
            f"T+5 {x['ret_5'].mean():+6.2%} 超额 {x['excess_next'].mean():+6.2%}"
        )

    show3("昨日涨停→今日断板", duan)
    show3("断板且今日下跌", duan[duan["ret1"] < 0])
    show3("断板且今日跌>5%", duan[duan["ret1"] < -0.05])
    show3("昨日2板+→今日断板", duan[duan["prev_lb2"] >= 2])
    show3("昨日2板+→今日跌>3%", duan[(duan["prev_lb2"] >= 2) & (duan["ret1"] < -0.03)])
    show3(
        "昨日空间板→今日断板",
        duan[
            duan["prev_lb2"]
            >= df.groupby("dt")["lb"].transform("max").shift(1).fillna(0)
        ],
    )

    # 按年
    print("\n[七、连板≥2 的次年收益]")
    y = x0[x0["lb"] >= 2].copy()
    y["yr"] = y["dt"].dt.year
    for yr, gg in y.groupby("yr"):
        print(
            f"  {yr}: n={len(gg):4d} 次日 {gg['ret_next_close'].mean():+6.2%} "
            f"胜率 {(gg['ret_next_close'] > 0).mean():5.1%} 次日涨停率 {gg['next_lu'].mean():5.1%}"
        )


if __name__ == "__main__":
    main()
