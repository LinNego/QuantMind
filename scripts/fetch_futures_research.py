#!/usr/bin/env python3
"""抓取国内商品期货主力连续日线（akshare 新浪接口），供商品期货趋势研究使用。

输出：data/research_futures/main_continuous/<CODE>.parquet（列：date, open, high, low, close, volume, open_interest, settle, symbol, name）
       data/research_futures/futures_symbols.csv
"""
from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import akshare as ak
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "research_futures"
MAIN = OUT / "main_continuous"
MAIN.mkdir(parents=True, exist_ok=True)

# 复用 QuantMind 已有品种表；去掉中金所股指/国债（非商品）
sys.path.insert(0, str(ROOT))
from backend.scripts.akshare_futures_sync import CN_MAIN  # noqa: E402

NON_COMMODITY = {"IF0", "IH0", "IC0", "IM0", "TF0", "TS0", "T0", "TL0"}
SYMBOLS = {k: v for k, v in CN_MAIN.items() if k not in NON_COMMODITY}

COL_MAP = {"日期": "date", "开盘价": "open", "最高价": "high", "最低价": "low",
           "收盘价": "close", "成交量": "volume", "持仓量": "open_interest", "动态结算价": "settle"}


def fetch(code: str, name: str):
    try:
        df = ak.futures_main_sina(symbol=code)
        if df is None or df.empty:
            return code, name, "empty", 0
        df = df.rename(columns=COL_MAP)
        df["date"] = pd.to_datetime(df["date"])
        for c in ["open", "high", "low", "close", "volume", "open_interest", "settle"]:
            if c not in df.columns:
                df[c] = pd.NA
            df[c] = pd.to_numeric(df[c], errors="coerce")
        df = df.dropna(subset=["close"]).sort_values("date")
        df["symbol"] = code
        df["name"] = name
        df.to_parquet(MAIN / f"{code}.parquet", index=False)
        return code, name, "ok", len(df)
    except Exception as exc:  # noqa: BLE001
        return code, name, f"err:{type(exc).__name__}:{str(exc)[:80]}", 0


def main():
    rows = []
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(fetch, c, n) for c, n in SYMBOLS.items()]
        for f in as_completed(futs):
            r = f.result()
            rows.append(r)
            print(*r, flush=True)
    meta = pd.DataFrame(rows, columns=["code", "name", "status", "rows"])
    meta.to_csv(OUT / "futures_symbols.csv", index=False)
    print("OK:", (meta.status == "ok").sum(), "/", len(meta))


if __name__ == "__main__":
    main()
