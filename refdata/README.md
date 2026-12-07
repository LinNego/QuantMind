# refdata —— 研究用小缓存（入库）

中间产物入库，只为**让回测在别的机器上可复现**。不要手工改，改了就重跑生成脚本。

## 一、文件来源

| 文件 | 大小 | 内容 | 生成命令 |
|---|---|---|---|
| `core_nav.parquet` | 69K | 核心策略日频 NAV（2400 天，含现金） | `--rebuild-core --aw-file refdata/aw_synth.csv` |
| `exposure.parquet` | 3K | 每月 e（129 个月） | 同上 |
| `core_nav_b30.parquet` / `core_nav_nb.parquet` | 69K ×2 | 核心日频 NAV：广度<30% 压 e / 不压 e（同一条 4.2% 债腿，用于回撤对照） | `python scripts/build_core_nav_variants.py` |
| `core_nav_b30fcf.parquet` | 69K | 有广度 + 932365 风格开关（强且广度<30% → e=0）的核心 NAV | `python scripts/build_core_nav_variants.py` |
| `aw_bond42.csv` | 82K | 合成债腿 4.2%/年（每日 0.042/243），供上面两条核心与卫星回测共用 | 同上 |
| `aw_synth.csv` | **必需** | 闲钱全天候日收益（`dt,aw_ret`，或 `dt,symbol,close` 的 511220/512890） | 券商导出后放这里 |
| `val_month2.parquet` | 13M | 卫星②的估值月末面板（原厂版，约 533k 行 × 5 列） | `--rebuild-panel`（需 valuation 数据集） |
| `val_month2_derived.parquet` | 6.6M | 同上的**派生版**：pb/市值取 `6_ml_datasets/l1_factors`，TTM 由 `3_financial_data/income` 单季滚 4 期 | `python scripts/build_val_panel.py` |
| `val_month.parquet` | 12M | 行业清单草稿用估值面板（少一列 `revenue_ttm`） | `research_industry_checklist.py --rebuild` |
| `index_cyb.parquet` | 177K | 创业板指 399006（4,004 天） | akshare `index_zh_daily_sina('sz399006')` |
| `index_zz2000.parquet` | 169K | 国证2000 399303（3,079 天） | akshare `index_zh_daily_sina('sz399303')` |
| `index_沪深300.parquet` | 91K | 沪深300 000300 | akshare `index_zh_daily_sina('sh000300')` |
| `index_中证500.parquet` | 81K | 中证500 000905 | 同上 |
| `index_中证1000.parquet` | 46K | 中证1000 000852 | 同上 |
| `index_科创50.parquet` | 26K | 科创50 000688（2020 起） | 同上 |
| `index_上证50.parquet` | 83K | 上证50 000016 | 同上 |

**两类来源：**

1. **本地 quantdb**（`$QM_QUANTDB_DATA_DIR`，默认 `data/quantdb`）—— 由 `eltdx_daily_update.py` 等同步脚本从通达信/东财落盘
2. **akshare 新浪接口**（`index_zh_daily_sina`）—— 指数日线，quantdb 的 `index_daily` 覆盖不全，所以单独拉

**入库范围：** `.gitignore` 里是「`refdata/*` 整目录忽略 + 下面逐个白名单」，
白名单 = 这张表里的文件。新增缓存要先进白名单，别再写 `!refdata/*.parquet`
（那种反向写法以后往 refdata/ 丢个大面板就会静默入库）。

## 二、大文件不放这里

全 A 日线矩阵放 `refdata_big/`（.gitignore 忽略），由下式**流式**重建：

```bash
python scripts/build_price_panel.py
# 来源：本地 DB 1_kline_data/daily_backward/dt=*/data.parquet（2,638 个交易日）
# 产出：refdata_big/{close_daily_backward,open_adj,high_adj,low_adj,amt}.parquet
# 规模：2,638 行 × 5,584 列，单个 128MB，合计约 640MB
# 耗时：约 6 分钟；峰值内存 ~1.6GB（逐日读 + 64 天一刷 row group，不随总行数增长）
```

**为什么分两处：** 小文件（<15MB）入库换可复现；大文件可重建、不值得占 git。

## 三、新机器上手顺序

```bash
git clone <repo> && cd QuantMind
python scripts/build_price_panel.py                     # 1) 大面板（6 分钟）
python scripts/build_val_panel.py                       # 2) ② 的信号面板（2 分钟，6.6MB 派生版）
python scripts/research_satellite.py --only 2           # 3) 复核卫星② → 27.94% / Calmar 1.42
python scripts/research_industry_checklist.py --screen  # 4) 出当前行业清单（仍需原厂面板）
```

1、2 步只依赖本地 quantdb，**整套可在仓库内独立复现**。第 4 步的 `--screen` 还要
厂商 `5_technical_derived/valuation`，见下。

## 四、当前缺口（别假装能复现）

- **`val_month2.parquet`（原厂）/ `val_month.parquet` 不在仓库里**。它们由
  `5_technical_derived/valuation` 压出来，而 `data/quantdb` 下只有
  `1_kline_data` / `2_base_sector` / `3_financial_data` / `6_ml_datasets` —— **没有 5_**。
  「一分钟重建」的前提不成立。谁手上有源数据，谁提交一次这 25MB。
- **② 已经用 `val_month2_derived.parquet` 绕开了**（`scripts/build_val_panel.py`，
  来自 `l1_factors` + `income`，2 分钟、6.6MB）。它和原厂面板不是同一份数据：
  pb 有一个约 0.85× 的常数缩放（滚动分位不受影响）、市值在约 2400~3200 亿处被截断
  （只影响超大市值的组内排序）、TTM 由单季净利滚 4 期（覆盖率 93%）。
  **所以 ② 的 27.94% 与原厂面板的 28.59% 不可逐位对比**，差的 0.64pp 是面板差异。
  卫星①③ 不受影响（只用指数）。
- **`aw_synth.csv` 不在仓库里**，所以 `--rebuild-core` 现在会**拒绝执行**而不是
  静默丢掉全天候腿（少了它核心会掉 1.5~2pp，和入库的 `core_nav.parquet` 不可比）。
- 财报不再入库：旧版 `fin_pit.pkl` 是 pandas pickle，跨 pandas 版本反序列化会
  `NotImplementedError: M8[us]`（pandas 2.x 读不了 3.x 写的 pickle）。现在
  `research_satellite.py` 运行时直接读 `3_financial_data/{balance,cashflow}/{sym}.parquet`，
  按 `m_anntime` 做点时对齐，只读用到的股票。

## 五、口径提醒

`core_nav.parquet` 是**旧版记账口径**，`research_takeprofit.py` 的
`simulate()` 一改就得重跑；卫星侧的口径（前视、交易成本、现金锁定）见
`scripts/research_satellite.py` 顶部 docstring。指标一律以脚本打印为准，
**不要再手抄进文档**。
