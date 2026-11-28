#!/usr/bin/env python3
"""重建大文件价格面板（不入库，放 refdata_big/）

从 quantdb 的日线宽表（一天一个 dt=YYYYMMDD/data.parquet）流式拼成
「日期 × 股票」矩阵：逐日读、分块写 row group，内存只跟 block 大小有关
（默认 64 天 × 5 字段 ≈ 14MB），不随总行数增长。

产出（--kind daily_backward，默认）：
    close_daily_backward.parquet   后复权收盘
    open_adj / high_adj / low_adj / amt.parquet

--kind daily_unadjusted 另存一套（*_unadjusted），不会覆盖后复权文件。
两个 kind 的文件名互不相交，所以 --force 也不会写错标的。

数据源路径按 QM_QUANTDB_DATA_DIR → <repo>/data/quantdb 解析，
不再写死 /opt/quantmind/...（本机这样会 glob 到 0 个文件）。

用法：
    python scripts/build_price_panel.py                    # 全量，约 1-2 分钟
    python scripts/build_price_panel.py --limit 120        # 冒烟测试
    python scripts/build_price_panel.py --kind daily_unadjusted
"""
from __future__ import annotations

import argparse
import glob
import os
import resource
import time
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

REPO = Path(__file__).resolve().parent.parent
DEFAULT_DB = Path(os.environ.get("QM_QUANTDB_DATA_DIR", REPO / "data" / "quantdb"))
DEFAULT_OUT = REPO / "refdata_big"

FIELDS = ("close", "open", "high", "low", "amount")

# kind → 每个字段的输出文件名。两套名字互不相交，避免 --kind 写串。
NAMES: dict[str, dict[str, str]] = {
    "daily_backward": {
        "close": "close_daily_backward",
        "open": "open_adj",
        "high": "high_adj",
        "low": "low_adj",
        "amount": "amt",
    },
    "daily_unadjusted": {
        "close": "close_daily_unadjusted",
        "open": "open_unadjusted",
        "high": "high_unadjusted",
        "low": "low_unadjusted",
        "amount": "amt_unadjusted",
    },
}


def db_dir(arg: Path | None) -> Path:
    """数据源根目录：命令行 > 环境变量 > <repo>/data/quantdb。"""
    p = Path(arg) if arg else DEFAULT_DB
    if not (p / "1_kline_data").is_dir():
        raise SystemExit(
            f"quantdb 路径不对：{p}\n"
            "  - 用 --db 指定，或设 QM_QUANTDB_DATA_DIR\n"
            f"  - 本机默认应是 {REPO / 'data' / 'quantdb'}"
        )
    return p


def find_files(root: Path, kind: str) -> tuple[list[str], list[pd.Timestamp]]:
    files = sorted(glob.glob(str(root / "1_kline_data" / kind / "dt=*" / "data.parquet")))
    if not files:
        raise SystemExit(f"{kind} 下没有 dt=*/data.parquet，检查 {root}")
    dates = []
    for f in files:
        tag = Path(f).parent.name[3:]  # dt=20200102 → 20200102
        try:
            dates.append(pd.Timestamp(tag))
        except ValueError as e:
            raise SystemExit(f"目录名不是 dt=YYYYMMDD：{Path(f).parent.name}") from e
    return files, dates


def symbol_union(files: list[str]) -> pd.Index:
    """扫一遍 symbol 列拿全集（只读一列，内存 O(股票数)）。"""
    seen: set[str] = set()
    for f in files:
        seen |= set(pd.read_parquet(f, columns=["symbol"])["symbol"].unique())
    return pd.Index(sorted(seen))


def check_day_columns(files: list[str], fields: tuple[str, ...]) -> None:
    """确认字段都在（不同批次的日线表列可能不一致）。"""
    cols = {c.name for c in pq.read_schema(files[0])}
    missing = [f for f in fields if f not in cols]
    if missing:
        raise SystemExit(f"日线表缺字段 {missing}，现有列 {sorted(cols)}")


class PanelSink:
    """一个字段一个 sink：攒满 block 天就写一个 row group。"""

    def __init__(self, path: Path, symbols: pd.Index, block: int, force: bool):
        self.path = path
        self.done = path.exists() and not force
        if self.done:
            return
        # 用 0 行原型表推 schema：ParquetWriter 只在构造时写文件级 metadata，
        # 手搓 schema 会丢 pandas 索引信息，读回来就变成 RangeIndex + 一列 time。
        proto = pd.DataFrame(
            np.empty((0, len(symbols))),
            index=pd.DatetimeIndex([], name="time"),
            columns=[str(s) for s in symbols],
        )
        self.schema = pa.Table.from_pandas(proto, preserve_index=True).schema
        self.tmp = path.with_suffix(path.suffix + ".tmp")
        self.writer = pq.ParquetWriter(self.tmp, self.schema, compression="zstd")
        self.symbols = [str(s) for s in symbols]
        self.buf = np.full((block, len(symbols)), np.nan)
        self.dates: list[pd.Timestamp] = []
        self.n = 0
        self.rows = 0

    def add(self, date: pd.Timestamp, pos: np.ndarray, vals: np.ndarray) -> None:
        if self.done:
            return
        self.buf[self.n, pos] = vals
        self.dates.append(date)
        self.n += 1
        if self.n == len(self.buf):
            self.flush()

    def flush(self) -> None:
        if self.n == 0:
            return
        idx = pd.DatetimeIndex(self.dates, name="time")
        df = pd.DataFrame(self.buf[: self.n], index=idx, columns=self.symbols)
        self.writer.write_table(pa.Table.from_pandas(df, schema=self.schema, preserve_index=True))
        self.rows += self.n
        self.buf[: self.n] = np.nan
        self.dates.clear()
        self.n = 0

    def close(self) -> None:
        if self.done:
            print(f"  跳过 {self.path.name}（已存在，--force 可覆盖）")
            return
        self.flush()
        self.writer.close()
        os.replace(self.tmp, self.path)
        size = self.path.stat().st_size / 1e6
        print(f"  {self.path.name}  {self.rows} 行 × {len(self.symbols)} 列  {size:.0f}MB")


def build(
    root: Path,
    out: Path,
    kind: str,
    fields: tuple[str, ...],
    block: int = 64,
    force: bool = False,
    limit: int | None = None,
) -> None:
    if kind not in NAMES:
        raise SystemExit(f"--kind 只能是 {sorted(NAMES)}")
    files, dates = find_files(root, kind)
    if limit:
        files, dates = files[:limit], dates[:limit]
    print(f"{kind}: {len(files)} 个交易日文件，扫描 symbol 全集…")
    check_day_columns(files, fields)
    symbols = symbol_union(files)
    print(f"  股票 {len(symbols)} 只，字段 {list(fields)}，block={block} 天")

    out.mkdir(parents=True, exist_ok=True)
    names = NAMES[kind]
    sinks = {
        fld: PanelSink(out / f"{names[fld]}.parquet", symbols, block, force)
        for fld in fields
    }
    colpos = pd.Series(np.arange(len(symbols)), index=symbols)

    t0 = time.time()
    dup_days = 0
    for i, f in enumerate(files):
        d = pd.read_parquet(f, columns=["symbol", *fields])
        if not d["symbol"].is_unique:
            dup_days += 1
            d = d.drop_duplicates("symbol", keep="last")
        pos = colpos.reindex(d["symbol"]).to_numpy()
        if np.isnan(pos).any():
            raise SystemExit(f"{f} 出现了全集外的 symbol，重新跑一次")
        pos = pos.astype(np.intp)
        for fld in fields:
            sinks[fld].add(dates[i], pos, d[fld].to_numpy(dtype="float64"))
        if (i + 1) % 500 == 0:
            print(f"  已读 {i + 1}/{len(files)}  ({time.time() - t0:.0f}s)")

    for s in sinks.values():
        s.close()
    if dup_days:
        print(f"  ⚠ {dup_days} 个交易日有重复 symbol，已按最后一条保留")
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024  # Linux: KiB → MB
    print(f"完成，{time.time() - t0:.0f}s，峰值内存 {peak:.0f}MB")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--kind", default="daily_backward", choices=sorted(NAMES))
    ap.add_argument("--fields", default=",".join(FIELDS))
    ap.add_argument("--db", type=Path, help="quantdb 根目录（默认 $QM_QUANTDB_DATA_DIR 或 data/quantdb）")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--block", type=int, default=64, help="每多少个交易日刷一个 row group")
    ap.add_argument("--limit", type=int, help="只处理前 N 天（冒烟测试）")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    fields = tuple(f.strip() for f in args.fields.split(",") if f.strip())
    build(
        db_dir(args.db),
        args.out,
        args.kind,
        fields,
        block=args.block,
        force=args.force,
        limit=args.limit,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
