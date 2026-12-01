# -*- coding: utf-8 -*-
"""生成 执行表.xlsx：9 笔打勾清单 + 自动汇总 + 规则卡。

用法:
    python scripts/make_execution_xlsx.py
"""
from pathlib import Path
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.formatting.rule import FormulaRule

FONT="微软雅黑"; C_DARK="1F3864"; C_HEAD="2F5597"; C_LIGHT="D9E2F3"; C_GREY="F2F2F2"
C_GREEN="E2EFDA"; C_YELLOW="FFF2CC"
thin=Side(style="thin",color="BFBFBF"); BORDER=Border(left=thin,right=thin,top=thin,bottom=thin)

wb=Workbook()
# ================= 执行表 =================
ws=wb.active; ws.title="执行表"; ws.sheet_view.showGridLines=False
for k,v in {"A":6,"B":10,"C":24,"D":10,"E":13,"F":11,"G":8,"H":11,"I":13,"J":10,"K":12,"L":30}.items():
    ws.column_dimensions[k].width=v
ws.merge_cells("A1:L1")
c=ws["A1"]; c.value="中概互联（513050）· 10 万定投执行表"
c.font=Font(name=FONT,size=16,bold=True,color="FFFFFF"); c.fill=PatternFill("solid",fgColor=C_DARK)
c.alignment=Alignment(vertical="center"); ws.row_dimensions[1].height=30
ws.merge_cells("A2:L2")
c=ws["A2"]; c.value="用法：成交后填 H（成交价）和 I（成交金额），J 自动算份数，状态改为「已投」，汇总页自动更新。未成交的留空。"
c.font=Font(name=FONT,size=9,color="595959"); c.alignment=Alignment(vertical="center")
ws.row_dimensions[2].height=20

params=[("总预算（元）",100000),("当前价（元）",0.877),("计划开始日","2026-12-02"),("计划期限","36 个月（至 2029-12）")]
for i,(label,val) in enumerate(params):
    r=4+i
    ws.merge_cells(start_row=r,start_column=1,end_row=r,end_column=2)
    c=ws.cell(r,1,label); c.font=Font(name=FONT,size=10,bold=True)
    ws.merge_cells(start_row=r,start_column=3,end_row=r,end_column=4)
    c=ws.cell(r,3,val); c.font=Font(name=FONT,size=10,bold=True,color="C00000")
    c.fill=PatternFill("solid",fgColor=C_YELLOW); c.border=BORDER; c.alignment=Alignment(horizontal="center")

HEAD=9
headers=["序号","批次","触发条件","参考价","计划金额(元)","参考份数","状态","实际成交价","实际金额(元)","实际份数","完成日期","备注"]
for j,h in enumerate(headers,1):
    c=ws.cell(HEAD,j,h); c.font=Font(name=FONT,size=10,bold=True,color="FFFFFF")
    c.fill=PatternFill("solid",fgColor=C_HEAD); c.border=BORDER
    c.alignment=Alignment(horizontal="center",vertical="center",wrap_text=True)
ws.row_dimensions[HEAD].height=32

rows=[
 (1,"首笔","现在（3 个交易日内）",0.877,14000,"分 2 笔买入；先看溢价"),
 (2,"首笔","现在（3 个交易日内）",0.877,13000,"溢价 >1.5% 则推迟到次日"),
 (3,"首笔","现在（3 个交易日内）",0.877,13000,"三笔合计 4 万"),
 (4,"时间档","2027-01-10 前后",0.877,10000,"不看价格，按月执行"),
 (5,"时间档","2027-02-10 前后",0.877,10000,"春节前提前或顺延"),
 (6,"时间档","2027-03-10 前后",0.877,10000,"FOMC 前后，照投"),
 (7,"价格档","收盘价 ≤ 0.840",0.840,10000,"先触发则时间档顺延，避免超预算"),
 (8,"价格档","收盘价 ≤ 0.800",0.800,10000,"跌破 0.80 与时间档合并执行"),
 (9,"价格档","收盘价 ≤ 0.750",0.750,10000,"最后一档，投完即满仓"),
]
start=HEAD+1
for i,(no,batch,cond,px,amt,note) in enumerate(rows):
    rr=start+i
    for j,v in enumerate([no,batch,cond,px,amt,None,"未投",None,None,None,None,note],1):
        c=ws.cell(rr,j,v); c.border=BORDER; c.font=Font(name=FONT,size=10)
        c.alignment=Alignment(horizontal="center" if j not in (3,12) else "left",
                              vertical="center",wrap_text=(j in (3,12)))
    ws.cell(rr,4).number_format="0.000"; ws.cell(rr,5).number_format="#,##0"
    ws.cell(rr,8).number_format="0.000"; ws.cell(rr,9).number_format="#,##0.00"
    ws.cell(rr,11).number_format="yyyy-mm-dd"
    ws.cell(rr,6,f"=ROUND(E{rr}/D{rr}/100,0)*100").number_format="#,##0"
    ws.cell(rr,10,f'=IF(OR(H{rr}="",I{rr}=""),"",ROUND(I{rr}/H{rr}/100,0)*100)').number_format="#,##0"
    if batch=="首笔":
        for j in range(1,13): ws.cell(rr,j).fill=PatternFill("solid",fgColor="EEF3FA")
    ws.row_dimensions[rr].height=26
end=start+len(rows)-1

tr=end+1
ws.cell(tr,2,"合计"); ws.cell(tr,5,f"=SUM(E{start}:E{end})").number_format="#,##0"
ws.cell(tr,9,f"=SUM(I{start}:I{end})").number_format="#,##0.00"
ws.cell(tr,10,f"=SUM(J{start}:J{end})").number_format="#,##0"
for j in range(1,13):
    c=ws.cell(tr,j); c.border=BORDER; c.fill=PatternFill("solid",fgColor=C_LIGHT)
    c.font=Font(name=FONT,size=10,bold=True); c.alignment=Alignment(horizontal="center")

dv=DataValidation(type="list",formula1='"未投,已投,跳过"',allow_blank=False)
ws.add_data_validation(dv); dv.add(f"G{start}:G{end}")
ws.conditional_formatting.add(f"A{start}:L{end}",
    FormulaRule(formula=[f'$G{start}="已投"'],fill=PatternFill("solid",bgColor=C_GREEN)))

tips=("执行纪律：① 买前看溢价率，>1.5% 改场外 006327 或等次日；② 用限价单，别市价；"
      "③ 避开开盘前 10 分钟与收盘前 5 分钟；④ 4 万首笔拆成 2-3 笔，不追求买在最低点。")
ws.merge_cells(start_row=tr+2,start_column=1,end_row=tr+2,end_column=12)
c=ws.cell(tr+2,1,tips); c.font=Font(name=FONT,size=9,color="7F6000")
c.fill=PatternFill("solid",fgColor=C_YELLOW); c.alignment=Alignment(wrap_text=True,vertical="center")
ws.row_dimensions[tr+2].height=34
ws.freeze_panes=f"A{start}"
ws.print_area=f"A1:L{tr+2}"; ws.page_setup.orientation="landscape"
ws.page_setup.fitToWidth=1; ws.sheet_properties.pageSetUpPr.fitToPage=True

# ================= 汇总 =================
w2=wb.create_sheet("汇总"); w2.sheet_view.showGridLines=False
for k,v in {"A":3,"B":20,"C":15,"D":15,"E":14,"F":14,"G":10}.items(): w2.column_dimensions[k].width=v
w2.merge_cells("A1:G1")
c=w2["A1"]; c.value="持仓汇总（自动计算，只需更新 C3 当前价）"
c.font=Font(name=FONT,size=14,bold=True,color="FFFFFF"); c.fill=PatternFill("solid",fgColor=C_DARK)
c.alignment=Alignment(vertical="center"); w2.row_dimensions[1].height=28

def metric(row,label,formula,fmt,bold=False,fill=None):
    c=w2.cell(row,2,label); c.font=Font(name=FONT,size=10,bold=True); c.border=BORDER
    c.fill=PatternFill("solid",fgColor=fill or C_GREY)
    c=w2.cell(row,3,formula); c.number_format=fmt; c.border=BORDER
    c.font=Font(name=FONT,size=11,bold=bold)

w2["B3"]="当前价（同步执行表 C5）"; w2["B3"].font=Font(name=FONT,size=11,bold=True,color="C00000")
w2["B3"].fill=PatternFill("solid",fgColor=C_YELLOW); w2["B3"].border=BORDER
w2["C3"]="='执行表'!C5"; w2["C3"].number_format="0.000"; w2["C3"].border=BORDER
w2["C3"].font=Font(name=FONT,size=12,bold=True,color="C00000")
w2["C3"].fill=PatternFill("solid",fgColor=C_YELLOW)

metric(4,"总预算（元）","='执行表'!C4","#,##0")
metric(5,"累计投入（元）",f"=SUM('执行表'!I{start}:I{end})","#,##0.00")
metric(6,"累计份数",f"=SUM('执行表'!J{start}:J{end})","#,##0")
metric(7,"平均成本",'=IF(C6=0,0,C5/C6)',"0.0000",bold=True)
metric(8,"当前市值",'=C6*C3',"#,##0.00")
metric(9,"浮动盈亏",'=C8-C5',"#,##0.00",bold=True)
metric(10,"收益率",'=IF(C5=0,0,C8/C5-1)',"0.0%",bold=True)
metric(11,"剩余预算",'=C4-C5',"#,##0.00")
metric(12,"已投进度",'=IF(C4=0,0,C5/C4)',"0.0%")

w2.merge_cells("B14:G14")
c=w2["B14"]; c.value="止盈线（按平均成本计算）"; c.font=Font(name=FONT,size=12,bold=True,color=C_DARK)
c.fill=PatternFill("solid",fgColor=C_LIGHT)
for j,h in enumerate(["档位","触发收益率","目标价","应卖份数","对应金额","动作",""],2):
    if not h: continue
    c=w2.cell(15,j,h); c.font=Font(name=FONT,size=9,bold=True,color="FFFFFF")
    c.fill=PatternFill("solid",fgColor=C_HEAD); c.border=BORDER
    c.alignment=Alignment(horizontal="center",wrap_text=True)
for i,(lab,ret,act) in enumerate([("第 1 档",0.30,"卖 1/3"),("第 2 档",0.50,"再卖 1/3"),("第 3 档",0.70,"清仓")]):
    rr=16+i
    w2.cell(rr,2,lab); w2.cell(rr,3,ret).number_format="0%"
    w2.cell(rr,4,f"=$C$7*C{rr}").number_format="0.000"
    if i<2: w2.cell(rr,5,"=ROUND($C$6/3,0)")
    else:   w2.cell(rr,5,"=$C$6-E16-E17")
    w2.cell(rr,5).number_format="#,##0"
    w2.cell(rr,6,f"=E{rr}*$C$3").number_format="#,##0"
    w2.cell(rr,7,act)
    for j in range(2,8):
        w2.cell(rr,j).border=BORDER; w2.cell(rr,j).font=Font(name=FONT,size=10)
        w2.cell(rr,j).alignment=Alignment(horizontal="center")

w2.merge_cells("B20:G20")
c=w2["B20"]; c.value="距下一档"; c.font=Font(name=FONT,size=12,bold=True,color=C_DARK)
c.fill=PatternFill("solid",fgColor=C_LIGHT)
for j,h in enumerate(["档位","触发价","距现价","计划金额","状态"],2):
    c=w2.cell(21,j,h); c.font=Font(name=FONT,size=9,bold=True,color="FFFFFF")
    c.fill=PatternFill("solid",fgColor=C_HEAD); c.border=BORDER
    c.alignment=Alignment(horizontal="center")
for i,(lab,px,amt) in enumerate([("价格档 1",0.84,10000),("价格档 2",0.80,10000),("价格档 3",0.75,10000)]):
    rr=22+i
    w2.cell(rr,2,lab); w2.cell(rr,3,px).number_format="0.000"
    w2.cell(rr,4,f"=C{rr}/$C$3-1").number_format="0.0%"
    w2.cell(rr,5,amt).number_format="#,##0"
    w2.cell(rr,6,f'=IF($C$3<={px},"已触发","等待")')
    for j in range(2,7):
        w2.cell(rr,j).border=BORDER; w2.cell(rr,j).font=Font(name=FONT,size=10)
        w2.cell(rr,j).alignment=Alignment(horizontal="center")

w2.merge_cells("B26:G26")
c=w2["B26"]; c.value="情景测算（按当前累计份数与平均成本）"; c.font=Font(name=FONT,size=12,bold=True,color=C_DARK)
c.fill=PatternFill("solid",fgColor=C_LIGHT)
for j,h in enumerate(["3 年后价格","涨跌幅","市值","盈亏","收益率"],2):
    c=w2.cell(27,j,h); c.font=Font(name=FONT,size=9,bold=True,color="FFFFFF")
    c.fill=PatternFill("solid",fgColor=C_HEAD); c.border=BORDER
    c.alignment=Alignment(horizontal="center")
for i,px in enumerate([0.75,0.80,0.877,1.00,1.20,1.47]):
    rr=28+i
    w2.cell(rr,2,px).number_format="0.000"
    w2.cell(rr,3,f"=B{rr}/$C$3-1").number_format="0.0%"
    w2.cell(rr,4,f"=$C$6*B{rr}").number_format="#,##0"
    w2.cell(rr,5,f"=D{rr}-$C$5").number_format="#,##0"
    w2.cell(rr,6,f"=IF($C$5=0,0,D{rr}/$C$5-1)").number_format="0.0%"
    for j in range(2,7):
        w2.cell(rr,j).border=BORDER; w2.cell(rr,j).font=Font(name=FONT,size=10)
        w2.cell(rr,j).alignment=Alignment(horizontal="center")
w2.print_area="A1:G33"; w2.page_setup.orientation="landscape"
w2.sheet_properties.pageSetUpPr.fitToPage=True; w2.page_setup.fitToWidth=1

# ================= 规则卡 =================
w3=wb.create_sheet("规则卡"); w3.sheet_view.showGridLines=False
w3.column_dimensions["A"].width=3; w3.column_dimensions["B"].width=12; w3.column_dimensions["C"].width=95
w3.merge_cells("B1:C1")
c=w3["B1"]; c.value="交易规则卡 · 开始前先读一遍"; c.font=Font(name=FONT,size=15,bold=True,color="FFFFFF")
c.fill=PatternFill("solid",fgColor=C_DARK); w3.row_dimensions[1].height=30
rules=[
 ("买入","总预算 10 万：4 万首笔 + 3 万时间档 + 3 万价格档。任何情况下不超过 10 万。"),
 ("买入","买前看溢价：513050 溢价 >1.5% 不买，改场外 006327 或等次日。"),
 ("买入","限价单、分批、避开开盘前 10 分钟和收盘前 5 分钟。"),
 ("买入","首笔 4 万在 3 个交易日内分 2-3 笔完成，不追求买在最低点。"),
 ("暂停","价格回到 1.20 以上（较现价 +37%）停止买入。"),
 ("止盈","浮盈 +30% 卖出 1/3；+50% 再卖 1/3；+70% 清仓。按份数执行。"),
 ("止盈","卖出资金回货基/短债，等价格回到 0.85 以下再启动下一轮。"),
 ("期限","36 个月（至 2029-12）。到期若仍在 0.85-0.95，减半仓，不无限期等待。"),
 ("作废","任意两条出现即停止定投并减仓：① 腾讯/阿里 2027 capex 指引继续上调；② 美联储 3 月后仍加息、美元破 110；③ 周线收盘 <0.78；④ 中概 ADR 退市实质进展；⑤ 阿里/美团利润率连续两季恶化。"),
 ("复盘","每月 1 次，只看 5 个数：累计投入、均本、市值、收益率、距下一档。不做日内决策。"),
 ("心态","浮亏 -10% 是正常的。首笔 4 万若跌到 0.75，浮亏约 -5,700 元，这是计划内成本。"),
]
r=3
for tag,text in rules:
    c1=w3.cell(r,2,tag); c1.font=Font(name=FONT,size=10,bold=True,color=C_DARK)
    c1.fill=PatternFill("solid",fgColor=C_LIGHT); c1.border=BORDER
    c1.alignment=Alignment(horizontal="center",vertical="center")
    c2=w3.cell(r,3,text); c2.font=Font(name=FONT,size=10)
    c2.alignment=Alignment(wrap_text=True,vertical="center"); c2.border=BORDER
    w3.row_dimensions[r].height=34 if len(text)<48 else 58
    r+=1
w3.merge_cells(start_row=r+1,start_column=2,end_row=r+1,end_column=3)
c=w3.cell(r+1,2,"本表为执行计划与情景测算，不构成投资建议。数据截至 2026-12-01 收盘。")
c.font=Font(name=FONT,size=9,italic=True,color="808080")

ws.sheet_properties.tabColor="2F5597"
w2.sheet_properties.tabColor="548235"
w3.sheet_properties.tabColor="BF8F00"
wb.calculation.fullCalcOnLoad = True
OUT = Path(__file__).resolve().parents[1] / "执行表.xlsx"
wb.save(OUT)
print(f"saved: {OUT}")
print("saved ok")
