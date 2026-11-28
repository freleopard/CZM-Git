# -*- coding: utf-8 -*-
r"""生成 config/specimen_config.xlsx —— 新体系的唯一工况/叠层/几何配置源。

三张表 + 说明页（字段设计见 文献案例定义.md §4 与 xlsx 内「说明」页）：
  表1 stack    叠层配置：case_id / layer_seq（自下而上） / mat_name / thickness_mm / n_layers_y
               n_layers_y = Y 向网格层数，可空（空 = 默认：AD 3 层 / 其他 5 层）
  表2 geometry 几何参数（宽表，2026-11-25 人工确认版）：每行一个 case_id，
               缺口驱动描述——缺口（无胶段）长度/位置 left/right + 裂尖长度
               （VCCT 设置参数）+ DCB/ENF 加载·约束点位置（加载点默认顶面、
               约束点默认底面）；裂尖 x / 胶接区 / ENF 跨距由缺口与点位推出
  表3 cases    工况清单：case_name / mode / case_id / test_file / gc_source / czm_init
  页4 说明     字段字典 + 推导规则（人工交互用，代码不读）

网格规则（v2_builder_common 同源实现）：
  · Y 向：AD 默认 3 层、其他材料默认 5 层（stack 显式值优先）；
  · X 向：带胶区段 dx = 5×最薄层单元高（x/y=5），无胶区段 dx = 2×带胶区段。

约定：
  · 界面层材料名固定为 AD（构建器与界面刚度计算的硬约定，下游不变）；
  · 叠层自下而上列出，AD 层以下 = 下臂、以上 = 上臂（与现行构建器几何模型同构）；
  · 带【占位】/【待确认】的值为推定假设，人工核对后可直接在 xlsx 中修改
    （重跑本脚本会覆盖 xlsx，请以修改后的本文件为准同步数据）。

运行：python config/_make_specimen_config.py
"""
import os

from openpyxl import Workbook
from openpyxl.comments import Comment
from openpyxl.styles import Font, PatternFill, Alignment

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "specimen_config.xlsx")

STACK = [
    # (case_id, [(layer_seq, mat_name, thickness_mm, n_layers_y), ...]) 自下而上
    # n_layers_y = Y 向网格层数（新规则默认 AD 3 / 其他 5）
    ("LC1", [
        (1, "CFRP_PLY", 3.0, 5),      # 下臂等效单层板【占位：原文未给单层等效模量】
        (2, "AD", 0.0685, 3),         # 层间富树脂界面层
        (3, "CFRP_PLY", 3.0, 5),      # 上臂
    ]),
    ("LC2", [
        (1, "AL", 3.0, 5),
        (2, "AD", 0.2, 3),            # 环氧胶 A（界面层）；变体胶 B 走 LC2B 案例卡
        (3, "AL", 3.0, 5),
    ]),
    ("LC2B", [
        (1, "AL", 3.0, 5),
        (2, "AD", 0.2, 3),            # 环氧胶 B（脆性，厚度沿用 0.2【占位：原文未给】）
        (3, "AL", 3.0, 5),
    ]),
    ("LC3", [
        (1, "SI", 0.675, 5),
        (2, "AD", 0.005, 3),          # PI 键合膜（界面层）
        (3, "SI", 0.675, 5),
    ]),
]

# (case_id, L, W, notch_len_dcb, side_dcb, notch_len_enf, side_enf, tip_len,
#  dcb_load_x, dcb_fix_x, dcb_load_w, enf_load_x, enf_fix1_x, enf_fix2_x,
#  relax_len, 备注) —— 2026-11-25 人工确认值（缺口驱动；单位 mm）
GEOMETRY = [
    # ENF 缺口口径（三例统一）：缺口在右，长度 = 右悬臂段 + 跨内 a0，
    # 裂尖位于加载点与右支点之间、距右支点 a0，裂纹朝加载点方向扩展。
    # LC1 a0=30（[R1] 试验口径，旧表 bond_end_enf=70+30=100 的镜像等价）：
    #   缺口 = [140,240]（右悬臂 70 + a0 30），裂尖 x=140。
    # LC2/LC2B a0=20：缺口 = [100,140]（右悬臂 20 + a0 20），裂尖 x=100。
    ("LC1", 240, 21, 50, "right", 100, "right", 0.1,
     235, 235, 10, 120, 70, 170, 0.3,
     "ENF：裂尖 x=140（距右支点 a0=30），缺口=[140,240]；加载点 x=120 落在粘接段，裂纹朝加载点扩展"),
    ("LC2", 140, 25, 40, "right", 40, "right", 0.08,
     135, 135, 10, 70, 20, 120, 0.3,
     "ENF：裂尖 x=100（距右支点 a0=20），缺口=[100,140]；加载点 x=70 落在粘接段 [0,100]"),
    ("LC2B", 140, 25, 40, "right", 40, "right", 0.08,
     135, 135, 10, 70, 20, 120, 0.3,
     "同 LC2（胶 B 变体）"),
    ("LC3", 40, 8, 10, "right", 10, "right", 0.05,
     39, 39, 2, None, None, None, 0.01,
     "无 ENF 工况（ENF 加载/支点留空；缺口参数已备）"),
]

CASES = [
    # (case_name, mode, case_id, test_file, gc_source, czm_init, mat_card)
    # czm_init：分号分隔的 键=值 对（Tn/Ts 迭代初值 MPa；stab = Damage
    # Stabilization，LC3 微尺度取 1e-6，缺省 1e-4）
    ("LC1-CFRP-DCB", "DCB", "LC1", "LC1-CFRP-DCB.xlsx", "[R1] G_IC=0.2787 N/mm", "", "MAT_LC1_CFRP"),
    ("LC1-CFRP-ENF", "ENF", "LC1", "LC1-CFRP-ENF.xlsx", "[R1] G_IIC=0.52993 N/mm", "", "MAT_LC1_CFRP"),
    ("LC2-AL-DCB",   "DCB", "LC2", "LC2-AL-DCB.xlsx",   "[R2] G_IC=0.539 N/mm",
     "Tn=19.6; Ts=18.3", "MAT_LC2_A"),
    ("LC2-AL-ENF",   "ENF", "LC2", "LC2-AL-ENF.xlsx",   "[R2] G_IIC=2.892 N/mm",
     "Tn=19.6; Ts=18.3", "MAT_LC2_A"),
    ("LC2-ALB-DCB",  "DCB", "LC2B", "LC2-ALB-DCB.xlsx", "[R2] G_IC=0.249 N/mm",
     "Tn=31.9; Ts=18.6", "MAT_LC2_B"),
    ("LC2-ALB-ENF",  "ENF", "LC2B", "LC2-ALB-ENF.xlsx", "[R2] G_IIC=0.600 N/mm",
     "Tn=31.9; Ts=18.6", "MAT_LC2_B"),
    ("LC3-SIPI-DCB", "DCB", "LC3", "LC3-SIPI-DCB.xlsx", "[R3] Gc=0.00543 N/mm",
     "Tn=0.5; stab=1e-6", "MAT_LC3_SIPI"),
]

GHEAD = ["case_id", "total_length", "width",
         "notch_len_dcb", "notch_side_dcb", "notch_len_enf", "notch_side_enf",
         "tip_len", "dcb_load_x", "dcb_fix_x", "dcb_load_w",
         "enf_load_x", "enf_fix1_x", "enf_fix2_x",
         "relax_len", "备注"]

GCMT = {
    "total_length": "试件总长 (mm)",
    "width": "试件宽度 (mm)",
    "notch_len_dcb": "DCB 缺口（无胶段）长度 (mm)；裂尖 x = total_length - notch_len_dcb（缺口在右时）",
    "notch_side_dcb": "DCB 缺口位置：无胶段在试件 left / right 端",
    "notch_len_enf": "ENF 缺口（无胶段）长度 (mm)",
    "notch_side_enf": "ENF 缺口位置：left / right",
    "tip_len": "裂尖长度 (mm)：VCCT 设置参数（NTIED 绑定段末端放松区）",
    "dcb_load_x": "DCB 加载点位置 x (mm)——默认作用在顶面（上方 RP 拉伸）",
    "dcb_fix_x": "DCB 约束点位置 x (mm)——默认作用在底面（下方 RP 全固定）",
    "dcb_load_w": "DCB 加载耦合区宽度 (mm)（分布耦合面宽）",
    "enf_load_x": "ENF 加载点位置 x (mm)——默认作用在顶面（跨中加载）",
    "enf_fix1_x": "ENF 约束点 1 位置 x (mm)——默认作用在底面（左支点，全固定）",
    "enf_fix2_x": "ENF 约束点 2 位置 x (mm)——默认作用在底面（右支点，竖向简支）",
    "relax_len": "放松段长度 (mm)（裂尖网格过渡硬点）",
}

GDOC = [
    ["列名", "含义", "单位", "约定 / 推导", "与旧表关系"],
    ["case_id", "工况组编号", "-", "与 stack / cases 表关联", "沿用"],
    ["total_length", "试件总长", "mm", "-", "沿用"],
    ["width", "试件宽度", "mm", "-", "沿用"],
    ["notch_len_dcb", "DCB 缺口（无胶段）长度", "mm", "无胶段 = 上下臂分离、无界面层的区段", "原 a0_dcb"],
    ["notch_side_dcb", "DCB 缺口位置", "-", "left / right：无胶段位于试件左端或右端", "新增（原隐含“裂缝段在加载端”）"],
    ["notch_len_enf", "ENF 缺口（无胶段）长度", "mm", "-", "原 a0_enf + bond_end_enf 组合换算"],
    ["notch_side_enf", "ENF 缺口位置", "-", "left / right", "新增（原 _enf_bond_side 规则隐含）"],
    ["tip_len", "裂尖长度（VCCT 设置参数）", "mm", "VCCT 绑定段末端的裂尖放松区长度", "原 run_batch RUN_TIP_LEN（0.05）"],
    ["dcb_load_x", "DCB 加载点位置", "mm", "默认作用于顶面（上方 RP 加载）", "原 x_load = L - load_zone/2 推导值，现改为人工直填"],
    ["dcb_fix_x", "DCB 约束点位置", "mm", "默认作用于底面（下方 RP 全固定）", "原与加载点同 x（隐含），现显式化"],
    ["dcb_load_w", "DCB 加载耦合区宽度", "mm", "分布耦合面宽度", "原 load_zone"],
    ["enf_load_x", "ENF 加载点位置", "mm", "默认作用于顶面；须落在粘接段", "原 x_load = 左支点 + span/2 推导值"],
    ["enf_fix1_x", "ENF 约束点 1 位置", "mm", "默认作用于底面；左支点（全固定）", "原 x_support_L 推导值"],
    ["enf_fix2_x", "ENF 约束点 2 位置", "mm", "默认作用于底面；右支点（竖向简支）", "原 x_support_R 推导值"],
    ["relax_len", "放松段长度（网格过渡）", "mm", "-", "沿用"],
    ["", "", "", "", ""],
    ["推导规则", "", "", "", ""],
    ["裂尖 x", "", "", "缺口在 right：x_tip = total_length - notch_len；缺口在 left：x_tip = notch_len", "替代原 bond_end_dcb / bond_end_enf"],
    ["ENF 跨距", "", "", "span = enf_fix2_x - enf_fix1_x", "替代原 span_enf"],
    ["胶接区", "", "", "从试件端到裂尖（缺口的另一侧）；bond_start 不再单列（当前全部为 0）", "-"],
    ["网格 X 向", "", "", "带胶区段 dx = 5×最薄层单元高（x/y=5）；无胶区段 dx = 2×带胶区段", "替代原分段表 1:5/1:100"],
    ["网格 Y 向", "", "", "AD 默认 3 层；其他材料默认 5 层（stack n_layers_y 显式值优先）", "替代旧 PI/不锈钢特殊规则"],
    ["表面约定", "", "", "加载点默认顶面；约束点默认底面", "-"],
    ["", "", "", "", ""],
    ["【说明】", "", "", "重跑本脚本会覆盖 xlsx；人工改参请同步改本文件对应数据", "-"],
]


def main():
    wb = Workbook()
    ws1 = wb.active
    ws1.title = "stack"
    ws1.append(["case_id", "layer_seq", "mat_name", "thickness_mm", "n_layers_y", "备注"])
    for case_id, layers in STACK:
        for seq, mat, t, ny in layers:
            ws1.append([case_id, seq, mat, t, ny,
                        "界面层（构建器硬约定名 AD）" if mat == "AD" else ""])

    ws2 = wb.create_sheet("geometry")
    ws2.append(GHEAD)
    for j, h in enumerate(GHEAD, start=1):
        if h in GCMT:
            ws2.cell(row=1, column=j).comment = Comment(GCMT[h], "config")
        c = ws2.cell(row=1, column=j)
        c.font = Font(bold=True)
        c.fill = PatternFill("solid", start_color="DDEBF7")
        c.alignment = Alignment(horizontal="center")
    for row in GEOMETRY:
        ws2.append(list(row))
    for j in range(2, len(GHEAD)):
        ws2.column_dimensions[ws2.cell(row=1, column=j).column_letter].width = 14
    ws2.column_dimensions[ws2.cell(row=1, column=len(GHEAD)).column_letter].width = 60
    ws2.freeze_panes = "B2"

    ws3 = wb.create_sheet("cases")
    ws3.append(["case_name", "mode", "case_id", "test_file", "gc_source",
                "czm_init", "mat_card", "备注"])
    for row in CASES:
        ws3.append(list(row))

    wd = wb.create_sheet("说明")
    for row in GDOC:
        wd.append(row)
    for j, w in enumerate((16, 26, 8, 60, 46), start=1):
        wd.column_dimensions[wd.cell(row=1, column=j).column_letter].width = w
    for j in range(1, 6):
        c = wd.cell(row=1, column=j)
        c.font = Font(bold=True)
        c.fill = PatternFill("solid", start_color="DDEBF7")

    wb.save(OUT)
    print("已生成 %s（stack %d 行 / geometry %d 行宽表 / cases %d 行 / 说明页）"
          % (OUT, sum(len(ls) for _cid, ls in STACK), len(GEOMETRY), len(CASES)))


if __name__ == "__main__":
    main()
