# -*- coding: utf-8 -*-
"""
聚宽（JoinQuant）回测版：主板微盘 15 只策略
  核心：全市场主板市值最小 15 只（10-50 亿、1.5-10 元、5日均额>=2000万、上市>=120天、非 ST、剔立案）
        + e 择时（国证2000>MA200→1/0.5；广度<30%→0.3；1月半仓；4月空仓；932365 强+广度<30%→0）
        + 20% 触价止盈 + 压舱石 80% 511220 / 20% 512890
  卫星① 恐慌反弹：159915，5%，7 日；
  卫星② 个股超跌：20日跌>=20% + 当日涨>=5% 非涨停 + 当日>=20 只，5 只市值最小，15%/5%，20 日。
  初始资金 10 万（整手）。
用法：把本文件贴进 JQ 回测；把 investigation.csv 放到 JQ 研究目录，运行时改 INV_CSV 路径。
"""
from jqdata import *
from jqdata import finance
import pandas as pd
import numpy as np
from datetime import timedelta
from dateutil.relativedelta import relativedelta

TOPK = 15; MV_MIN, MV_MAX = 10.0, 50.0; PX_MIN, PX_MAX = 1.5, 10.0
AMT_MIN = 2e7; LIST_DAYS = 120; TP = 0.20
INV_DAYS = 730                     # 立案：近 N 天剔除（官方脚本 120 / 近期回测 730，可调）
BOND, DIV = '511220.XSHG', '512890.XSHG'
SAT1_ETF = '159915.XSHE'; SAT1_W = 0.05; SAT1_HOLD = 7; SAT1_CD = 20
SAT2_N = 5; SAT2_W_HI = 0.15; SAT2_W_LO = 0.05; SAT2_HOLD = 20; SAT2_CD = 20
INV_CSV = 'investigation.csv'

# ---------------- 立案调查表（从 QuantMind data/regulatory/events.parquet 导出） ----------------
try:
    _inv = pd.read_csv(INV_CSV, dtype={'symbol': str})
    _inv['d'] = pd.to_datetime(_inv['announce_date'].astype(str))
    INV = _inv.groupby('symbol')['d'].apply(list).to_dict()
except Exception as e:
    log.warn('investigation.csv 未加载：%s（立案过滤将失效）' % e); INV = {}

def _inv_bad(code, d):
    for x in INV.get(code, []):
        if (d - x).days <= INV_DAYS: return True
    return False

def initialize(context):
    set_benchmark('000300.XSHG')
    set_option('use_real_price', True)
    set_option('avoid_future_data', True)
    set_order_cost(OrderCost(open_tax=0, close_tax=0.0005, open_commission=0.0000875,
        close_commission=0.0000875, close_today_commission=0, min_commission=5), type='stock')
    g.e = 1.0; g.target = []; g.pending = False
    g.cost = {}                    # 持仓成本（止盈用）
    g.sat1_left = 0; g.sat1_cd = 0
    g.sat2 = None; g.sat2_cd = 0; g.sat2_hold = set()
    g.month_picks = []             # 本月核心持仓（用于卖出判断）
    run_monthly(monthly_signal, monthday=-1, time='15:00')
    run_daily(trade_open, time='open')
    run_daily(sat_daily, time='14:50')
    run_daily(tp_check, time='every_bar')

def _breadth(d):
    """全 A 收盘 > MA20 的占比"""
    stocks = get_all_securities(['stock'], date=d).index.tolist()
    px = get_price(stocks, end_date=d, count=21, frequency='1d', fields=['close'], panel=False)
    if isinstance(px, pd.DataFrame):
        if 'code' in px.columns: px = px.pivot(index='time', columns='code', values='close')
    ma20 = px.rolling(20, min_periods=20).mean()
    ok = (px > ma20).iloc[-1]
    return float(ok.mean()), stocks, px

def _picks(context, d):
    allsec = get_all_securities(['stock'], date=d)
    main = [s for s in allsec.index if s[:3] in ('600','601','603','605','000','001','002','003')]
    q = query(valuation.code, valuation.market_cap).filter(
        valuation.code.in_(main), valuation.market_cap >= MV_MIN, valuation.market_cap <= MV_MAX)
    f = get_fundamentals(q, date=d).set_index('code')['market_cap'].sort_values()
    cand = list(f.index)
    if not cand: return []
    close5 = get_price(cand, end_date=d, count=5, frequency='1d', fields=['close'], fq='none', panel=False)
    money5 = get_price(cand, end_date=d, count=5, frequency='1d', fields=['money'], fq='none', panel=False)
    if 'code' in getattr(close5, 'columns', []): close5 = close5.pivot(index='time', columns='code', values='close')
    if 'code' in getattr(money5, 'columns', []): money5 = money5.pivot(index='time', columns='code', values='money')
    st = get_extras('is_st', cand, end_date=d, count=1, df=True).iloc[-1]
    out = []
    for c in cand:
        sd = allsec.loc[c, 'start_date']
        if (d - pd.Timestamp(sd)).days < LIST_DAYS: continue
        if bool(st.get(c, False)): continue
        if _inv_bad(c, d): continue
        px = close5[c].iloc[-1]; amt = money5[c].mean()
        if not (PX_MIN <= px <= PX_MAX) or amt < AMT_MIN: continue
        out.append(c)
        if len(out) >= TOPK: break
    return out

def _e(context, d, breadth):
    zz = attribute_history('399303.XSHE', 200, '1d', ['close'])['close']
    e = 0.5 if zz.iloc[-1] < zz.mean() else 1.0
    if breadth < 0.30: e = min(e, 0.3)
    try:
        fcf = attribute_history('932365.XSHG', 200, '1d', ['close'])['close']
        if breadth < 0.30 and fcf.iloc[-1] > fcf.mean(): e = 0.0
    except Exception:
        pass
    nm = (d + relativedelta(months=1)).month
    if nm == 1: e = min(e, 0.5)
    if nm == 4: e = 0.0
    return e

def monthly_signal(context):
    d = context.current_dt
    br, _, _ = _breadth(d)
    e = _e(context, d, br)
    g.e = e; g.target = _picks(context, d); g.pending = True
    log.info('[月度] %s 广度=%.1f%% e=%.2f 目标=%s' % (d.date(), br*100, e, ','.join(g.target[:5]) + '...'))

def trade_open(context):
    if not g.pending: return
    total = context.portfolio.total_value
    tgt = set(g.target)
    # 卖：上月核心持仓中不在新目标的（保留卫星/压舱石）
    for c in list(context.portfolio.positions):
        if c in (BOND, DIV, SAT1_ETF): continue
        if c in g.sat2_hold: continue
        if c not in tgt:
            order_target_value(c, 0)
    # 压舱石 80/20
    order_target_value(BOND, total * (1 - g.e) * 0.8)
    order_target_value(DIV, total * (1 - g.e) * 0.2)
    # 微盘 e 仓，等权
    for c in g.target:
        order_target_value(c, total * g.e / TOPK)
    g.month_picks = list(g.target)
    g.pending = False
    log.info('[调仓] %s 卖出/买入完成 e=%.2f' % (context.current_dt.date(), g.e))

def tp_check(context):
    """触价止盈：最新价 >= 成本*1.2 -> 卖出（run_daily every_bar，分钟级）"""
    if not g.month_picks: return
    cur = get_current_data()
    for c in list(g.month_picks):
        if c not in context.portfolio.positions: continue
        pos = context.portfolio.positions[c]
        cost = pos.cost_basis if getattr(pos, 'cost_basis', None) else g.cost.get(c)
        if not cost:
            g.cost[c] = cost = pos.last_sale_price; continue
        px = cur[c].last_price
        if px and px >= cost * (1 + TP):
            order_target_value(c, 0)
            g.month_picks.remove(c)
            log.info('[止盈] %s 成本 %.2f → %.2f' % (c, cost, px))

# ---------------- 卫星① 恐慌反弹 5%（159915，7 日） ----------------
def _ld_count(d):
    stocks = get_all_securities(['stock'], date=d).index.tolist()
    p = get_price(stocks, end_date=d, count=2, frequency='1d', fields=['close'], panel=False)
    if 'code' in getattr(p, 'columns', []): p = p.pivot(index='time', columns='code', values='close')
    r = p.iloc[-1] / p.iloc[-2] - 1
    return int((r <= -0.095).sum())

def _weak_fcf():
    try:
        f = attribute_history('932365.XSHG', 200, '1d', ['close'])['close']
        return bool(f.iloc[-1] < f.mean())
    except Exception:
        return True

def _ret20(s):
    p = attribute_history(s, 21, '1d', ['close'])['close']
    return p.iloc[-1] / p.iloc[0] - 1

def sat_daily(context):
    d = context.current_dt
    total = context.portfolio.total_value
    # ① 持仓/冷却
    if g.sat1_left > 0:
        g.sat1_left -= 1
        if g.sat1_left == 0:
            order_target_value(SAT1_ETF, 0); g.sat1_cd = SAT1_CD
            log.info('[卫星①] 卖出'); 
    elif g.sat1_cd > 0:
        g.sat1_cd -= 1
    # ② 持仓/冷却
    if g.sat2 and g.sat2['left'] > 0:
        g.sat2['left'] -= 1
        if g.sat2['left'] == 0:
            for c in g.sat2['codes']: order_target_value(c, 0)
            g.sat2_hold -= set(g.sat2['codes']); g.sat2 = None; g.sat2_cd = SAT2_CD
            log.info('[卫星②] 卖出')
    else:
        if g.sat2_cd > 0: g.sat2_cd -= 1
    # 触发（14:50）
    br, _, _ = _breadth(d)
    if g.sat1_left == 0 and g.sat1_cd == 0 and g.e >= 0.3:
        if (br < 0.15 or _ld_count(d) > 100) and _weak_fcf():
            # 次日涨>3% 放弃：这里先下单前一日尾盘（回测简化：次日 9:30 用开盘价差）
            order_target_value(SAT1_ETF, total * SAT1_W)
            g.sat1_left = SAT1_HOLD
            log.info('[卫星①] 触发 广度=%.1f%%' % (br*100))
    if g.sat2 is None and g.sat2_cd == 0:
        allsec = get_all_securities(['stock'], date=d)
        main = [s for s in allsec.index if s[:3] in ('600','601','603','605','000','001','002','003')]
        px = get_price(main, end_date=d, count=21, frequency='1d', fields=['close'], panel=False, fq='none')
        if 'code' in getattr(px, 'columns', []): px = px.pivot(index='time', columns='code', values='close')
        r20 = px.iloc[-1] / px.iloc[0] - 1; r1 = px.iloc[-1] / px.iloc[-2] - 1
        cur = get_current_data()
        sig = [c for c in main if r20.get(c, 0) <= -0.20 and r1.get(c, 0) >= 0.05
               and cur[c].last_price < cur[c].high_limit]
        if len(sig) >= 20:
            mc = get_fundamentals(query(valuation.code, valuation.market_cap).filter(
                valuation.code.in_(sig)), date=d).set_index('code')['market_cap'].sort_values()
            codes = list(mc.index[:SAT2_N])
            w = SAT2_W_HI if g.e <= 0.301 else SAT2_W_LO
            for c in codes: order_target_value(c, total * w / len(codes))
            g.sat2 = {'codes': codes, 'left': SAT2_HOLD}; g.sat2_hold = set(codes)
            log.info('[卫星②] 触发 %d 只，选 %s' % (len(sig), ','.join(codes)))
