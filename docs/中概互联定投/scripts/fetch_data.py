#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""拉取恒生科技 / 恒生指数 / 中概互联 ETF 日线到 data/*.csv。

用法:
    python scripts/fetch_data.py

数据源: 东方财富 push2his 接口（前复权，fqt=1）。
"""
from __future__ import annotations

import json
import time
import urllib.request
from pathlib import Path

import pandas as pd

BASE = Path(__file__).resolve().parents[1]
DATA = BASE / "data"
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}
SYMBOLS = [("124.HSTECH", "hstech"), ("100.HSI", "hsi"), ("1.513050", "etf513050")]


def kline(secid: str, lmt: int = 100000) -> pd.DataFrame:
    url = (
        f"https://push2his.eastmoney.com/api/qt/stock/kline/get?secid={secid}"
        "&fields1=f1,f2,f3,f4"
        "&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"
        f"&klt=101&fqt=1&beg=0&end=20500101&lmt={lmt}"
    )
    req = urllib.request.Request(url, headers=UA)
    r = json.loads(urllib.request.urlopen(req, timeout=20).read())
    d = r["data"]
    cols = ["date", "open", "close", "high", "low", "volume", "amount",
            "amplitude", "pct", "chg", "turnover"]
    df = pd.DataFrame([x.split(",") for x in d["klines"]], columns=cols)
    for c in cols[1:]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df["date"] = pd.to_datetime(df["date"])
    df.attrs["name"] = d["name"]
    return df.set_index("date")


def main() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    for secid, fn in SYMBOLS:
        df = kline(secid)
        df.to_csv(DATA / f"{fn}.csv")
        print(f"{fn:10s} {df.attrs['name']:8s} {df.index.min().date()} ~ "
              f"{df.index.max().date()}  n={len(df)}  close={df['close'].iloc[-1]:.3f}")
        time.sleep(0.5)


if __name__ == "__main__":
    main()
