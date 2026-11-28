# -*- coding: utf-8 -*-
r"""V2 整合版 · 数据层：测试数据抽取 / 工况表构建 / 叠层解析 / 占位材料卡。

本模块为纯数据层（不 import Abaqus 相关模块），被 run_v1.py 调用：

1. 测试抽取（stage: test）
   扫描 0_Test-Result\*.xlsx（每文件 1 个 Sheet，3 试件 × 位移/载荷-宽度 6 列），
   逐列取最大值；文件名约定 <胶>-<界面>-<条件>-<工况>.xlsx（如 A-Cu-常温常湿-DCB）
   映射为规范命名（基础信息表 ANALYSE 分表去掉 VCCT-/CZM- 前缀，如 AD_A-CU-DCB-DRY）。
   输出 <OUT_ROOT>\test_extract.csv：原文件名 + 每列最大值 + 规范命名 + 末列备注规范编号。
   目标力 P = 三试件"载荷/宽度"峰值的均值（与 14.09 / 174.11 的历史来源方式一致）。

2. 叠层（基础信息表 AD-PI / AD-CU 分表）
   分表自上而下依次列出：不锈钢 / 结构胶 / PI(上臂 7.5) / AD / PI(下臂 12) / 结构胶 /
   不锈钢（AD-CU 在 AD 与下臂 PI 之间多一层 CU 10）。DRY/WET 两列给各层厚度。
   解析为上臂（界面起向上：AD → PI_U → 结构胶 → 不锈钢）与下臂（界面起向下：
   CU 或 PI → 结构胶 → 不锈钢）两组层定义；AD 层材料名统一为 AD（材料卡与
   czm_v3_builder 界面刚度计算均按 AD 命名，见 REQUIRED_MATERIALS / interface_stiffness）。

3. 占位材料卡（0_MAT\MAT_AD_<X>_<Dry|Wet>.inp）
   仅缺失时由 MAT_Dry.inp / MAT_Wet.inp（D 胶）复制生成 A/B/C/D × Dry/Wet 共 8 张，
   卡头标注"占位、待实测"；已存在的卡一律不覆盖（人工改参数后不会被冲掉）。
   AD 材料名保持 AD 不改（下游代码硬约定），换胶只换卡内 E 值。

路径全部由 run_v1.py 注入（本模块不写死任何路径）。
"""

import csv
import glob
import os
import re

import v2_sched
from v2_builder_common import layer_n_y

try:
    import openpyxl
except ImportError:                                   # pragma: no cover
    openpyxl = None

# ---------------------------------------------------------------------------
# 命名映射
# ---------------------------------------------------------------------------
# 测试文件名首字母 → AD 类型（基础信息表 ANALYSE 分表的 AD_TYPE）
AD_TOKEN = {"A": "AD_A", "B": "AD_B", "C": "AD_C", "D": "AD_D"}
# 测试文件名界面字段（大小写不敏感）→ 规范命名中的界面字段
IFACE_TOKEN = {"PI": "PI", "CU": "CU"}
# 条件字段中的湿态关键词（命中任一 → WET，否则 DRY）
MOIST_WET_KEYS = ("55", "吸湿", "RH")
# 基础信息表叠层分表的材料名 → 材料卡材料名（AD 统一 AD）
_MAT_MAP = {"STAINLESS": "STAINLESS", "STRUCT_ADH": "STRUCT_ADH",
            "PI": "PI", "CU": "CU", "AD": "AD"}
# ANALYSE 分表名（实际为 ANALYSE；兼容口述的 ANALYSIS 变体）
_RE_ANALYSE = re.compile(r"^ANALYS", re.IGNORECASE)

SPEC_COLS = ["规范命名", "AD类型", "界面", "湿度", "工况"]

# ---------------------------------------------------------------------------
# ★ V2 X 向分段表（SA 方案；单位 mm）
#   ratio → dx = 最薄层(3.333 μm) × ratio；VCCT/CZM 允许各配一套网格。
#   DCB：0~45 已脱开区 1:50（历史收敛轮次 CSDMG 前沿位置）；45~70 裂纹路径 1:10；
#        70~90 缺口段 1:50；90~100 RP 耦合加载区 1:20。
#   ENF：0~15 悬臂端 1:50；15~82 跨距+裂纹全程路径+支点 80 接触区 1:10；
#        82~100 缺口段远端 1:50。
# ---------------------------------------------------------------------------
X_BANDS = {
    "CZM": {
        # ★ UA 方案（经验规则：裂缝区截面网格 1:5，
        #   其他区域长宽比很大/很小不影响收敛 → 全部 1:100；加载区只要求
        #   加载点/支点/硬点精确落点。dx = t_min(3.333 μm) × ratio。）
        # DCB：细区 30~70（V2 R7 实测前沿 50.1，开裂段 ~19.9 mm + 向左 20 mm）
        "DCB": [(0, 30, 100), (30, 70, 5), (70, 100, 100)],
        # ENF：裂纹从 70 向支点 20 全程扫过 → 细区 20~70（V1 路径全区皆可能
        # 成裂尖）；支点 80 在 1:100 段（接触区长宽比大无碍）
        "ENF": [(0, 20, 100), (20, 70, 5), (70, 100, 100)],
    },
    # VCCT 暂不重跑（结果沿用 V1 dx=0.05）；若重跑可独立调整此表
    "VCCT": {
        "DCB": [(0, 30, 100), (30, 70, 5), (70, 100, 100)],
        "ENF": [(0, 20, 100), (20, 70, 5), (70, 100, 100)],
    },
}


def get_x_bands(solver, load_type):
    """求解器（CZM/VCCT）+ 加载形式 → x 向分段表；None = 不启用（走 core/far）。"""
    return X_BANDS.get(str(solver).upper(), {}).get(str(load_type).upper())

# 测试抽取 CSV 列：
#   G:I = 位移列最大值（曲线末端，仅参考）；J:L = 载荷列最大值（逐列取最大）；
#   M:O = 各试件"载荷最大处的位移"（峰值位置）；
#   P = 目标力（三试件载荷峰值均值）；
#   Q = 目标位移（★ 三试件"载荷峰值处位移"的均值，仿真代入；
#       原口径是位移最大值均值=曲线末端，导致仿真必须算完整个扩展尾段）。
TEST_CSV_COLS = (["文件名"] + SPEC_COLS
                 + ["试件%d_位移max_mm" % i for i in (1, 2, 3)]
                 + ["试件%d_载荷max_Nmm" % i for i in (1, 2, 3)]
                 + ["试件%d_峰值位移_mm" % i for i in (1, 2, 3)]
                 + ["目标力P_三试件均值_Nmm",
                    "目标位移δ_峰值位移均值_mm", "备注_规范编号"])


# ---------------------------------------------------------------------------
# 文件名解析 → 规范命名
# ---------------------------------------------------------------------------
def parse_test_filename(path):
    """<胶>-<界面>-<条件>-<工况>.xlsx → 工况 dict；不符合约定返回 None。

    例：A-Cu-常温常湿-DCB.xlsx → {spec: AD_A-CU-DCB-DRY, ad_type: AD_A,
    interface: CU, moisture: DRY, load_type: DCB}
    """
    stem = os.path.splitext(os.path.basename(path))[0]
    parts = [p.strip() for p in stem.split("-")]
    if len(parts) != 4:
        return None
    ad, iface, _cond, ltype = parts
    ad = AD_TOKEN.get(ad.upper())
    iface = IFACE_TOKEN.get(iface.upper())
    ltype = ltype.upper()
    if not ad or not iface or ltype not in ("DCB", "ENF"):
        return None
    moisture = "WET" if any(k in _cond for k in MOIST_WET_KEYS) else "DRY"
    return {"spec": "%s-%s-%s-%s" % (ad, iface, ltype, moisture),
            "ad_type": ad, "interface": iface, "moisture": moisture,
            "load_type": ltype, "cond": _cond}


def read_analyse_specs(info_xlsx):
    """基础信息表 ANALYSE 分表 → 规范命名集合（去掉 VCCT-/CZM- 前缀）。"""
    wb = _load_wb(info_xlsx)
    if wb is None:
        return set()
    sn = next((s for s in wb.sheetnames if _RE_ANALYSE.match(s)), None)
    if not sn:
        return set()
    specs = set()
    for row in wb[sn].iter_rows(min_row=3, values_only=True):
        name = row[1] if len(row) > 1 else None
        if isinstance(name, str) and "-" in name:
            specs.add(re.sub(r"^(VCCT|CZM)-", "", name.strip()))
    return specs


# ---------------------------------------------------------------------------
# 叠层解析（AD-PI / AD-CU 分表）
# ---------------------------------------------------------------------------
def _load_wb(xlsx_path):
    if openpyxl is None:
        raise RuntimeError("缺少 openpyxl（读取 xlsx 必需）：pip install openpyxl")
    return openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)


def _mk_layer(name, t_mm):
    """叠层表行 → 模型层定义 dict（与 czm_v3_builder 层定义同构）。

    Y 向层数规则唯一实现在 v2_builder_common.layer_n_y（不锈钢 10 层；
    界面侧薄 PI ≤10 μm 2 层；其余 3 层），此处不再重复判断。
    X 向尺寸由 builder 的 X_RATIO_CORE/X_RATIO_FAR（核心 1:10 / 远场 1:20）给出。
    """
    mat = _MAT_MAP.get(name.upper())
    if mat is None:
        raise ValueError("叠层表材料名 %r 无法映射到材料卡材料名" % name)
    return {"mat": mat, "t": float(t_mm), "n_y": layer_n_y(mat, float(t_mm))}


def read_stacks(info_xlsx):
    """AD-PI / AD-CU 分表 → {界面: {"upper": {"DRY": [...], "WET": [...]},
    "lower": {...}}}。

    分表行序（自上而下）：不锈钢 / 结构胶 / PI(7.5) / AD / [CU] / PI(12) /
    结构胶 / 不锈钢。以 AD 行为界：
      上臂（界面起向上）= AD + 逆转 AD 之上各行 → [AD, PI7.5, 结构胶, 不锈钢]；
      下臂（界面起向下）= AD 之下各行原序 → [CU 或 PI12, 结构胶, 不锈钢]。
    """
    wb = _load_wb(info_xlsx)
    stacks = {}
    for iface, sn in (("PI", "AD-PI"), ("CU", "AD-CU")):
        if sn not in wb.sheetnames:
            raise ValueError("基础信息表缺少分表 %s（叠层信息必需）" % sn)
        rows = []
        for row in wb[sn].iter_rows(min_row=3, values_only=True):
            nm, t_dry, t_wet = (list(row) + [None, None, None])[:3]
            if (isinstance(nm, str) and nm.strip()
                    and isinstance(t_dry, (int, float))
                    and isinstance(t_wet, (int, float))):
                rows.append((nm.strip(), float(t_dry) / 1000.0,
                             float(t_wet) / 1000.0))
        i_ad = next((i for i, r in enumerate(rows) if r[0].upper() == "AD"), None)
        if i_ad is None:
            raise ValueError("%s 分表未找到 AD 层行" % sn)
        upper_dry = [_mk_layer(r[0], r[1]) for r in [rows[i_ad]] + rows[:i_ad][::-1]]
        upper_wet = [_mk_layer(r[0], r[2]) for r in [rows[i_ad]] + rows[:i_ad][::-1]]
        lower_dry = [_mk_layer(r[0], r[1]) for r in rows[i_ad + 1:]]
        lower_wet = [_mk_layer(r[0], r[2]) for r in rows[i_ad + 1:]]
        stacks[iface] = {"upper": {"DRY": upper_dry, "WET": upper_wet},
                         "lower": {"DRY": lower_dry, "WET": lower_wet}}
    return stacks


def apply_stack(cfg, case, stacks):
    """按工况界面/湿度把叠层表注入模型配置（cfg 自基准模型深拷贝而来）。

    上臂含 AD 的分区 = 粘接段（完整叠层）；带 y0 的分区 = 裂缝段
    （无 AD，缺口自 AD 顶面起铺，y0 = AD 厚度）。下臂为单一分区。
    """
    st = stacks[case["interface"]]
    upper = st["upper"][case["moisture"]]
    lower = st["lower"][case["moisture"]]
    ad_t = next(ly["t"] for ly in upper if ly["mat"] == "AD")
    for reg in cfg["upper"]["regions"]:
        if "y0" in reg:                      # 裂缝段（基准模型以 y0 缺口标记）
            reg["y0"] = ad_t
            reg["layers"] = [dict(ly) for ly in upper if ly["mat"] != "AD"]
        else:                                # 粘接段（含 AD）
            reg["layers"] = [dict(ly) for ly in upper]
    for reg in cfg["lower"]["regions"]:
        reg["layers"] = [dict(ly) for ly in lower]
    return cfg


# ---------------------------------------------------------------------------
# 占位材料卡（0_MAT\MAT_AD_<X>_<Dry|Wet>.inp）
# ---------------------------------------------------------------------------
_CARD_ANNOT = (
    "** ============================================================================\n"
    "** %s — %s 胶占位材料卡（%s）\n"
    "** ★ 占位卡：由 %s（D 胶）自动复制，E 值暂用 D 胶，★待实测替换★ ★\n"
    "** AD 材料名统一为 AD（czm/vcct 构建器 REQUIRED_MATERIALS 与界面刚度计算的\n"
    "** 硬约定）；换胶只改本卡 *Elastic 的 E 值。\n"
    "** 生成：run_v1.py 自动占位卡（已存在的卡不会被覆盖）\n"
    "** ============================================================================\n\n")


def ensure_cards(mat_dir):
    """确保 0_MAT 下 8 张占位卡齐备（仅缺失时生成；不覆盖已有卡）。"""
    src = {"Dry": os.path.join(mat_dir, "MAT_Dry.inp"),
           "Wet": os.path.join(mat_dir, "MAT_Wet.inp")}
    for s, p in src.items():
        if not os.path.isfile(p):
            raise FileNotFoundError("占位卡模板缺失: %s（0_MAT 下需有 MAT_Dry.inp / MAT_Wet.inp）" % p)
    made = []
    for token in ("A", "B", "C", "D"):
        for s in ("Dry", "Wet"):
            tgt = os.path.join(mat_dir, "MAT_AD_%s_%s.inp" % (token, s))
            if os.path.isfile(tgt):
                continue                     # 人工改参后不覆盖
            with open(src[s], "r", encoding="utf-8", errors="replace") as f:
                body = f.read()
            body = body.replace("AD_D", "AD")   # 模板卡（MAT_Dry/Wet）内仍为旧名
            ad = AD_TOKEN[token]
            head = _CARD_ANNOT % ("MAT_AD_%s_%s.inp" % (token, s), ad, s, os.path.basename(src[s]))
            with open(tgt, "w", encoding="utf-8") as f:
                f.write(head + body)
            made.append(os.path.basename(tgt))
    return made


def resolve_card(mat_dir, ad_type, moisture):
    """(AD类型, 湿度) → 材料卡路径；找不到返回 None（调用方跳过该工况）。"""
    m = "Dry" if moisture == "DRY" else "Wet"
    p = os.path.join(mat_dir, "MAT_AD_%s_%s.inp" % (ad_type.split("_")[-1], m))
    return p if os.path.isfile(p) else None


# ---------------------------------------------------------------------------
# 测试数据抽取
# ---------------------------------------------------------------------------
def _column_pairs(ws):
    """试验数据列配对（按表头定位；适配点 #8 两种格式兼容）：

    · 新 9 列（合成数据）：每试件 (位移 mm, 载荷 N, 载荷/宽度 N/mm)
      → 取 (位移, 载荷/宽度)——单位宽度口径，与流水线一致；
    · 旧 6 列：每试件 (位移, 载荷/宽度) 两列。
    定位方式：前 6 行内找含"位移"字样的表头行，逐个位移列配其右侧的
    载荷列（有"载荷…宽度"列时只认宽度列，避免 9 列格式误取 载荷N）；
    无表头时退回旧 6 列位置约定 (0,1)(2,3)(4,5)。
    """
    pairs = []
    for row in ws.iter_rows(min_row=1, max_row=6, values_only=True):
        cells = [str(c).strip() if c is not None else ""
                 for c in (list(row) + [None] * 12)[:12]]
        if not any("位移" in c for c in cells):
            continue
        has_width = any("载荷" in c and "宽度" in c for c in cells)
        for i, h in enumerate(cells):
            if "位移" not in h:
                continue
            if has_width:
                j = next((k for k in range(i + 1, len(cells))
                          if "载荷" in cells[k] and "宽度" in cells[k]), None)
            else:
                j = next((k for k in range(i + 1, len(cells))
                          if "载荷" in cells[k] and "宽度" not in cells[k]), None)
            if j is not None:
                pairs.append((i, j))
        break
    if not pairs:
        pairs = [(0, 1), (2, 3), (4, 5)]
    return pairs


def _extract_columns(path):
    """单文件逐试件取峰值 + 每试件载荷峰值及其对应位移。

    返回 dict：{"disp_max": [d1,d2,d3], "load_max": [p1,p2,p3],
    "disp_at_peak": [x1,x2,x3]}；单位 mm / N/mm。
    列结构见 _column_pairs（新 9 列合成数据 / 旧 6 列兼容）。

    A09：位移/载荷按**行配对**收集（每行 (δ, P) 成对，任一格缺失整行占位），
    不再逐列独立收集后 zip——旧行为在个别单元格为文本/空时会造成 δ 列与
    P 列错位、峰值位移取错。
    """
    wb = _load_wb(path)
    ws = wb[wb.sheetnames[0]]
    col_pairs = _column_pairs(ws)             # [(位移列, 载荷列), ...] 每试件一对
    pairs = [[] for _ in col_pairs]           # 每试件：[(δ,P) 或 None, ...]
    started = False
    for row in ws.iter_rows(values_only=True):
        vals = list(row) + [None] * 12
        if not started:
            # 数据起始行：首个试件的位移/载荷格均为数值（前面是试件号/表头/单位）
            d0, l0 = col_pairs[0]
            if isinstance(vals[d0], (int, float)) and isinstance(vals[l0], (int, float)):
                started = True
            else:
                continue
        for i, (di, li) in enumerate(col_pairs):
            dv, lv = vals[di], vals[li]
            if isinstance(dv, (int, float)) and isinstance(lv, (int, float)):
                pairs[i].append((float(dv), float(lv)))
            else:
                pairs[i].append(None)         # 行占位：保持行对齐（A09）
    if not started or not any(any(p is not None for p in pl) for pl in pairs):
        raise ValueError("未解析到数据行（前几行应为试件号/表头/单位）")
    disp_max, load_max, disp_at_peak = [], [], []
    for i in range(len(col_pairs)):
        pl = [p for p in pairs[i] if p is not None]
        if not pl:
            raise ValueError("%s：试件 %d 无有效 (δ,P) 数据行" % (path, i + 1))
        disp_max.append(max(d for d, _ in pl))
        pk = max(pl, key=lambda t: t[1])      # 行配对：载荷峰值所在位移
        load_max.append(pk[1])
        disp_at_peak.append(pk[0])
    return {"disp_max": disp_max, "load_max": load_max, "disp_at_peak": disp_at_peak}


def extract_tests(test_dir, info_xlsx, out_csv, write_csv=True):
    """stage: test 主入口。扫描 0_Test-Result 全部 xlsx → 逐列最大值表。

    返回 (rows, cases)：rows 为写 CSV 的行（dict），cases 为可运行的工况表
    （目标力 P = 三试件载荷峰值均值；无有效峰值的文件不进入工况表，仅在 CSV 中备注）。
    A12：write_csv=False 时只做内存解析不落盘（统计等只读调用方使用，
    不再重写 test_extract.csv 造成口径漂移风险）。
    """
    specs = read_analyse_specs(info_xlsx)
    rows, cases = [], []
    paths = sorted(glob.glob(os.path.join(test_dir, "*.xlsx")))
    for path in paths:
        fn = os.path.basename(path)
        if fn.startswith("~$"):
            continue
        info = parse_test_filename(path)
        row = {"文件名": fn}
        if info is None:
            row.update({k: "" for k in SPEC_COLS})
            row["目标力P_三试件均值_Nmm"] = ""
            row["备注_规范编号"] = "文件名不符合 <胶>-<界面>-<条件>-<工况> 约定，未纳入"
            rows.append(row)
            print("[test] [warn] %s：文件名不符合约定，未纳入" % fn)
            continue
        spec = info["spec"]
        row.update({"规范命名": spec, "AD类型": info["ad_type"],
                    "界面": info["interface"], "湿度": info["moisture"],
                    "工况": info["load_type"]})
        try:
            ex = _extract_columns(path)
        except Exception as e:
            row["目标力P_三试件均值_Nmm"] = ""
            row["备注_规范编号"] = "数据解析失败: %s" % e
            rows.append(row)
            print("[test] [warn] %s：数据解析失败（%s），未纳入" % (fn, e))
            continue
        for i in range(3):
            row["试件%d_位移max_mm" % (i + 1)] = ex["disp_max"][i]
            row["试件%d_载荷max_Nmm" % (i + 1)] = ex["load_max"][i]
            row["试件%d_峰值位移_mm" % (i + 1)] = ex["disp_at_peak"][i]
        peaks = ex["load_max"]
        p_target = sum(peaks) / len(peaks)
        # ★ 目标位移（现行口径）：每条曲线取"最大荷载所在位移"，
        #   三试件取均值。仿真加载到该位移即止（DCB ×1.05 / ENF ×1.0），
        #   不再算裂纹扩展后的长尾段 → 大幅降低计算时间。
        #   （原口径：位移列最大值=曲线末端均值，要求仿真必须算完整个尾段。）
        dps = ex["disp_at_peak"]
        d_target = sum(dps) / len(dps)
        row["目标力P_三试件均值_Nmm"] = p_target
        row["目标位移δ_峰值位移均值_mm"] = d_target
        note = "规范编号: VCCT-%s / CZM-%s" % (spec, spec)
        if specs and spec not in specs:
            note += "；未在基础信息表 ANALYSE 分表登记"
        row["备注_规范编号"] = note
        rows.append(row)
        if p_target <= 0 or d_target <= 0:
            print("[test] [warn] %s：峰值均值无效（P=%.4g, δ=%.4g），未纳入工况表"
                  % (fn, p_target, d_target))
            continue
        cases.append({
            "spec": spec, "ad_type": info["ad_type"],
            "interface": info["interface"], "moisture": info["moisture"],
            "load_type": info["load_type"], "target_P": float(p_target),
            "target_disp": float(d_target), "peaks": peaks, "src_file": fn,
            "vcct_job": "VCCT-" + spec, "czm_base": "CZM-" + spec,
        })
    # 备注列补写（row dict 序即列序）
    for r in rows:
        r.setdefault("备注_规范编号", "")
    if not write_csv:                      # A12：只读调用方不落盘
        return rows, cases

    def _do_write(target):
        with open(target, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=TEST_CSV_COLS)
            w.writeheader()
            for r in rows:
                w.writerow({k: _fmt_num(r.get(k)) for k in TEST_CSV_COLS})

    ok = v2_sched.safe_write(out_csv, _do_write)   # A11：原子写
    if ok:
        print("[test] %d 个文件 → %s（可运行工况 %d 个）" % (len(rows), out_csv, len(cases)))
    else:
        print("[test] 未发布（保留上份）：%s" % out_csv)
    return rows, cases


def load_test_extract(csv_path):
    """只读重建：从已落盘的 test_extract.csv 恢复 (rows, cases)（A12）。

    报告等只读调用方不再重新扫描 0_Test-Result / 重写 CSV——试验数据以
    上份归档 CSV 为唯一输入，避免报表阶段造成口径漂移。
    与 extract_tests 的 cases 结构一致（spec/ad_type/interface/moisture/
    load_type/target_P/target_disp/vcct_job/czm_base/src_file）。
    """
    if not os.path.isfile(csv_path):
        return [], []
    with open(csv_path, "r", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    cases = []
    for r in rows:
        spec = (r.get("规范命名") or "").strip()
        if not spec:
            continue
        try:
            p = float(r.get("目标力P_三试件均值_Nmm") or "")
            d = float(r.get("目标位移δ_峰值位移均值_mm") or "")
        except ValueError:
            continue
        if p <= 0 or d <= 0:
            continue
        cases.append({
            "spec": spec,
            "ad_type": (r.get("AD类型") or "").strip(),
            "interface": (r.get("界面") or "").strip(),
            "moisture": (r.get("湿度") or "").strip(),
            "load_type": (r.get("工况") or "").strip(),
            "target_P": p, "target_disp": d, "peaks": None,
            "src_file": (r.get("文件名") or "").strip(),
            "vcct_job": "VCCT-" + spec, "czm_base": "CZM-" + spec,
        })
    return rows, cases


def _fmt_num(v):
    if isinstance(v, float):
        return "%.6g" % v
    return v if v is not None else ""


# ===========================================================================
# ★ 4b 新链路：specimen_config.xlsx 驱动（文献案例 LC* 体系，无湿度体系）
# 上面各函数（AD_x-<界面>-<工况>-<湿度> 命名、AD-PI/AD-CU 分表、Dry/Wet 8 卡）
# 为旧链路，仅保留给 run_batch selftest / param_study / extract 的旧数据自检；
# 新流水线（test/vcct/czm 实算）一律走本节接口。
# 契约（文献案例定义.md §4 / core/v2_config.py）：
#   · 工况/材料卡/叠层/几何全部来自 config/specimen_config.xlsx 三表；
#   · 界面层材料名硬约定 AD；无 DRY/WET（单态）；材料卡按 cases.mat_card 直取；
#   · 几何为缺口驱动描述（2026-11-25 人工确认版）：缺口（无胶段）长度/位置
#     left/right + 裂尖长度（VCCT 设置参数）+ 加载·约束点位置显式给出；
#     裂尖 x、胶接区、ENF 支点/跨距全部由表值推出，不再用推导公式兜底。
# ===========================================================================
_CONFIG = None


def specimen_config():
    """specimen_config.xlsx 的 Config 单例（v2_config.load_config 缓存）。"""
    global _CONFIG
    if _CONFIG is None:
        import v2_config
        _CONFIG = v2_config.load_config()
    return _CONFIG


def parse_czm_init(s):
    """cases.czm_init 字段 → dict："Tn=19.6; Ts=18.3; stab=1e-6" → {"Tn": ..}。

    Tn/Ts = 对应模式迭代初值（MPa）；stab = Damage Stabilization（缺省走
    构建器默认 1e-4；LC3 微尺度在配置表中给 1e-6）。无效键值对静默忽略。
    """
    out = {}
    for part in str(s or "").split(";"):
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            try:
                out[k.strip()] = float(v.strip())
            except ValueError:
                pass
    return out


# 测试抽取 CSV 列（新链路；无 湿度/AD类型/界面 旧字段，改 案例/材料卡）
TEST_CSV_COLS_CFG = (["文件名", "规范命名", "案例", "工况", "材料卡"]
                     + ["试件%d_位移max_mm" % i for i in (1, 2, 3)]
                     + ["试件%d_载荷max_Nmm" % i for i in (1, 2, 3)]
                     + ["试件%d_峰值位移_mm" % i for i in (1, 2, 3)]
                     + ["目标力P_三试件均值_Nmm",
                        "目标位移δ_峰值位移均值_mm", "备注"])


def config_case_row(name, test_file):
    """cases 表单工况 → CSV 行骨架（解析失败时备注列记录原因）。"""
    cfg = specimen_config()
    c = cfg.get_case(name)
    return {"文件名": c["test_file"], "规范命名": name,
            "案例": c["case_id"], "工况": c["mode"], "材料卡": c["mat_card"]}


def config_cases(test_dir):
    """cases 表 + data/<test_file> 合成曲线 → 可运行工况表（新命名契约）。

    返回工况 dict 与旧链路 extract_tests 的契约键兼容（spec/load_type/
    target_P/target_disp/peaks/src_file/vcct_job/czm_base——报告/统计/主控
    不需要感知新旧差异），另含新链路专用键：
      case_id（叠层/几何键）、card（材料卡名）、t_ad（界面层厚 mm）、
      czm_init（dict，Tn/Ts/stab）、gc_source、materials（叠层材料名集合，
      构建器 REQUIRED_MATERIALS 参数化用——★ 在此填充而非 apply_case_model：
      CZM 换卡须先于 make_czm_config（构建期读卡算 Kn），存在时序依赖）；
    兼容键：interface = case_id（同组 DCB/ENF 分组键）、moisture = "STD"
    （单态占位，报告列沿用）、ad_type = 材料卡名（resolve 双路径共用）。
    同组判定：(ad_type, interface, moisture) —— LC2-AL-DCB/ENF 同组，
    LC2-ALB-* 因 case_id/材料卡不同自动成独立组。
    """
    cfg = specimen_config()
    cases = []
    for c in cfg.cases:
        path = os.path.join(test_dir, c["test_file"])
        try:
            ex = _extract_columns(path)
        except Exception as e:
            print("[test] [warn] %s：数据解析失败（%s），未纳入" % (c["test_file"], e))
            continue
        peaks = ex["load_max"]
        p_target = sum(peaks) / len(peaks)
        d_target = sum(ex["disp_at_peak"]) / len(ex["disp_at_peak"])
        if p_target <= 0 or d_target <= 0:
            print("[test] [warn] %s：峰值均值无效（P=%.4g, δ=%.4g），未纳入工况表"
                  % (c["test_file"], p_target, d_target))
            continue
        arms = cfg.arms(c["case_id"])
        cases.append({
            "spec": c["name"], "load_type": c["mode"], "case_id": c["case_id"],
            "interface": c["case_id"], "moisture": "STD",
            "ad_type": c["mat_card"], "card": c["mat_card"],
            "t_ad": float(arms["interface"]["t"]),
            # 叠层材料名集合 → 构建器 REQUIRED_MATERIALS 参数化（随卡/随案例校验）。
            # ★ 此处填充（非 apply_case_model）：CZM 换卡必须先于 make_czm_config
            # （构建期经 interface_stiffness 读卡算 Kn），时序上取不到后者填充的名单。
            "materials": sorted({l["mat"] for l in arms["upper"] + arms["lower"]}
                                | {arms["interface"]["mat"]}),
            "czm_init": parse_czm_init(c["czm_init"]),
            "gc_source": c["gc_source"],
            "target_P": float(p_target), "target_disp": float(d_target),
            "peaks": peaks, "src_file": c["test_file"],
            "vcct_job": "VCCT-" + c["name"], "czm_base": "CZM-" + c["name"],
        })
    return cases


def extract_tests_config(test_dir, out_csv, write_csv=True):
    """stage: test 主入口（新链路）：cases 表逐工况抽 P/δ 目标 → CSV。

    与旧 extract_tests 同返回结构 (rows, cases)：rows 为写 CSV 的行，
    cases 为可运行工况表（目标力 P = 三试件载荷峰值均值）。只解析 cases
    表登记的 test_file（不再全目录扫描、不做文件名解析）。
    """
    cfg = specimen_config()
    case_by_spec = {c["spec"]: c for c in config_cases(test_dir)}
    rows, cases = [], []
    for c in cfg.cases:
        row = config_case_row(c["name"], c["test_file"])
        try:
            ex = _extract_columns(os.path.join(test_dir, c["test_file"]))
        except Exception as e:
            row["备注"] = "数据解析失败: %s" % e
            rows.append(row)
            print("[test] [warn] %s：数据解析失败（%s），未纳入" % (c["test_file"], e))
            continue
        for i in range(3):
            row["试件%d_位移max_mm" % (i + 1)] = ex["disp_max"][i]
            row["试件%d_载荷max_Nmm" % (i + 1)] = ex["load_max"][i]
            row["试件%d_峰值位移_mm" % (i + 1)] = ex["disp_at_peak"][i]
        p_target = sum(ex["load_max"]) / 3.0
        d_target = sum(ex["disp_at_peak"]) / 3.0
        row["目标力P_三试件均值_Nmm"] = p_target
        row["目标位移δ_峰值位移均值_mm"] = d_target
        row["备注"] = "Gc 来源: %s" % (c["gc_source"] or "-")
        rows.append(row)
        if p_target <= 0 or d_target <= 0:
            print("[test] [warn] %s：峰值均值无效，未纳入工况表" % c["test_file"])
            continue
        cc = case_by_spec.get(c["name"])
        if cc is not None:
            cases.append(cc)
    for r in rows:
        r.setdefault("备注", "")
    if not write_csv:
        return rows, cases

    def _do_write(target):
        with open(target, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=TEST_CSV_COLS_CFG)
            w.writeheader()
            for r in rows:
                w.writerow({k: _fmt_num(r.get(k)) for k in TEST_CSV_COLS_CFG})

    ok = v2_sched.safe_write(out_csv, _do_write)
    if ok:
        print("[test] cases 表 %d 个工况 → %s（可运行工况 %d 个）"
              % (len(rows), out_csv, len(cases)))
    else:
        print("[test] 未发布（保留上份）：%s" % out_csv)
    return rows, cases


def load_test_extract_config(csv_path):
    """只读重建（新链路）：从 test_extract.csv 恢复 (rows, cases)。

    工况 dict 重建出 config_cases 的全部契约键（peaks/新链路专用键除外——
    t_ad/czm_init/材料清单由 apply_case_model / card_path 按配置现取）。
    """
    if not os.path.isfile(csv_path):
        return [], []
    with open(csv_path, "r", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    cfg = specimen_config()
    by_name = {c["name"]: c for c in cfg.cases}
    cases = []
    for r in rows:
        spec = (r.get("规范命名") or "").strip()
        if not spec or spec not in by_name:
            continue
        try:
            p = float(r.get("目标力P_三试件均值_Nmm") or "")
            d = float(r.get("目标位移δ_峰值位移均值_mm") or "")
        except ValueError:
            continue
        if p <= 0 or d <= 0:
            continue
        c = by_name[spec]
        arms = cfg.arms(c["case_id"])
        cases.append({
            "spec": spec, "load_type": c["mode"], "case_id": c["case_id"],
            "interface": c["case_id"], "moisture": "STD",
            "ad_type": c["mat_card"], "card": c["mat_card"],
            "t_ad": float(arms["interface"]["t"]),
            "czm_init": parse_czm_init(c["czm_init"]),
            "gc_source": c["gc_source"],
            "target_P": p, "target_disp": d, "peaks": None,
            "src_file": (r.get("文件名") or "").strip(),
            "vcct_job": "VCCT-" + spec, "czm_base": "CZM-" + spec,
        })
    return rows, cases


# ---------------------------------------------------------------------------
# 工况 → 模型配置注入（几何 + 叠层 + X 分段表；VCCT/CZM 构建器共用）
# ---------------------------------------------------------------------------
def _notch_of(g, mode):
    """geometry 行 + 工况模式 → (缺口长度, 缺口位置 left/right, 裂尖 x)。

    缺口 = 无胶段（上下臂分离、无界面层）。裂尖 x 由缺口位置推出：
    right → x_tip = total_length - notch_len；left → x_tip = notch_len。
    """
    L = float(g["total_length"])
    if mode == "DCB":
        nl, side = g["notch_len_dcb"], g["notch_side_dcb"]
    else:
        nl, side = g["notch_len_enf"], g["notch_side_enf"]
    if nl is None or side is None:
        raise ValueError("geometry 表缺 %s 缺口参数（notch_len/notch_side）"
                         % ("DCB" if mode == "DCB" else "ENF"))
    nl = float(nl)
    if not (0.0 < nl < L):
        raise ValueError("缺口长度 %g 越界（须 0 < notch_len < L=%g）" % (nl, L))
    x_tip = L - nl if side == "right" else nl
    return nl, side, x_tip


def _enf_bond_side(g):
    """ENF 粘接段朝向（2026-11-25 起：直接由缺口位置映射，不再用 a0/span 推断）。

    缺口在右 → 粘接段在左（"left"）；缺口在左 → 粘接段在右（"right"）。
    """
    _nl, side, _xt = _notch_of(g, "ENF")
    return "left" if side == "right" else "right"


def _case_x_bands(g, mode):
    """案例几何 → X 向分段表（2026-11-25 人工确认网格规则）。

    带胶区段 dx = 5×最薄层单元高（x/y = 5）；无胶区段 dx = 2×带胶区段
    （即 10×最薄层单元高）。分段表 ratio 相对最薄层（bands_columns 口径）：
    带胶区段 ratio=5、无胶区段 ratio=10，以裂尖 x_tip 分界。
    （旧体系 X_BANDS 为 100 mm 历史几何的查表，此处按案例几何同规则重算。）
    """
    L = float(g["total_length"])
    _nl, side, x_tip = _notch_of(g, mode)
    if side == "right":                     # 胶接段在左 [0, x_tip]
        return [(0.0, x_tip, 5.0), (x_tip, L, 10.0)]
    return [(0.0, x_tip, 10.0), (x_tip, L, 5.0)]   # 胶接段在右


def get_case_x_bands(case, solver="CZM"):
    """工况 → 当前 X 分段表（生成与网格一致性判据同源，杜绝口径漂移）。

    新链路按案例几何现算（_case_x_bands）；旧链路查静态 X_BANDS。
    """
    if "case_id" in case:
        g = specimen_config().get_geometry(case["case_id"])
        return _case_x_bands(g, case["load_type"])
    return get_x_bands(solver, case["load_type"])


def apply_case_model(cfg, case, stacks=None):
    """工况 → 模型配置注入（几何/叠层/分段表；VCCT 与 CZM 构建器通用）。

    新链路（case 含 case_id）：几何全部由 geometry 表缺口驱动（2026-11-25
    人工确认版）——缺口长度/位置推出裂尖 x 与胶接区；加载/约束点、裂尖长度
    （tip_len → 构建器 NTIED/内聚段末端放松）、放松段（relax_len → 网格
    过渡硬点）显式取自表值；叠层分区取 arms()；
    旧链路（selftest/param_study）：走 apply_stack + 静态 X_BANDS（原口径）。
    """
    if "case_id" not in case:                        # 旧链路（旧工况 dict）
        apply_stack(cfg, case, stacks)
        bands = get_x_bands("CZM", case["load_type"])
        if bands and not cfg.get("_dx_override"):
            cfg["_x_bands"] = bands
        return cfg

    cc = specimen_config()
    g = cc.get_geometry(case["case_id"])
    arms = cc.arms(case["case_id"])
    mode = case["load_type"]
    L = float(g["total_length"])
    _nl, side, x_tip = _notch_of(g, mode)
    bond_side = "left" if side == "right" else "right"

    def _ly(l):
        return {"mat": l["mat"], "t": float(l["t"]), "n_y": int(l["n_y"])}

    ad = arms["interface"]
    ad_t = float(ad["t"])
    upper = [_ly(l) for l in arms["upper"]]
    lower = [_ly(l) for l in arms["lower"]]

    cfg["type"] = mode
    cfg["L"] = L
    cfg["x_bond"] = x_tip                # 裂尖 x（= 缺口边界，胶接段末端）
    if mode == "DCB":
        if g["dcb_load_x"] is None or g["dcb_fix_x"] is None or g["dcb_load_w"] is None:
            raise ValueError("工况 %s：geometry 表缺 DCB 加载/约束点或耦合区宽"
                             % case["spec"])
        x_load = float(g["dcb_load_x"])
        x_fix = float(g["dcb_fix_x"])
        w_load = float(g["dcb_load_w"])
        # DCB 加载/约束点必须落在缺口（张开）段——错位即在这里报错
        in_notch = (x_load > x_tip) if side == "right" else (x_load < x_tip)
        if not in_notch:
            raise ValueError("工况 %s：DCB 加载点 x=%g 不在缺口段（缺口在 %s，裂尖=%g）"
                             % (case["spec"], x_load, side, x_tip))
        if (x_fix > x_tip) if side == "right" else (x_fix < x_tip):
            pass                          # 约束点同侧（现行口径与加载点同 x）
        else:
            raise ValueError("工况 %s：DCB 约束点 x=%g 不在缺口段（裂尖=%g）"
                             % (case["spec"], x_fix, x_tip))
        cfg["x_load"] = x_load
        cfg["w_load"] = w_load
        cfg["x_fix"] = x_fix              # RP_LOW 全固定点（可与加载点同 x）
    else:
        if (g["enf_load_x"] is None or g["enf_fix1_x"] is None
                or g["enf_fix2_x"] is None):
            raise ValueError("工况 %s：geometry 表缺 ENF 加载点/两支点位置"
                             % case["spec"])
        x_load = float(g["enf_load_x"])
        f1 = float(g["enf_fix1_x"])
        f2 = float(g["enf_fix2_x"])
        if not (0.0 <= f1 < f2 <= L):
            raise ValueError("工况 %s：ENF 支点位置无效（%g, %g，L=%g）"
                             % (case["spec"], f1, f2, L))
        in_glue = (x_load < x_tip) if side == "right" else (x_load > x_tip)
        if not in_glue:
            raise ValueError("工况 %s：ENF 加载点 x=%g 不在粘接段（缺口在 %s，裂尖=%g）"
                             % (case["spec"], x_load, side, x_tip))
        cfg["x_support_L"] = f1
        cfg["x_support_R"] = f2
        cfg["x_load"] = x_load
        cfg["_roller"] = False            # 节点三点加载（与现行口径一致）
        cfg["_bond_side"] = bond_side
    # 叠层分区：胶接段（界面层 AD 贴界面）+ 缺口段（无 AD）。
    # 缺口段 y0 = ad_t（2026-11-25 修订）：上臂是一块连续直板、位置处处不变
    # （顶面齐平，结构层与胶接段完全对齐）；缺口 = 缺失的胶层，在界面上方空出
    # ad_t 的初始间隙（DCB/ENF 同约定）。
    # 【旧约定已废弃】ENF 曾取 y0=0.0 求"裂面贴合零间隙"，但那会把缺口段整段
    # 上臂向下平移 ad_t（顶面台阶、结构层错位、非连续板），几何不物理。
    if side == "right":                   # 胶接段在左 [0, x_tip]，缺口在右
        glue, notch = (0.0, x_tip), (x_tip, L)
    else:                                 # 胶接段在右，缺口在左
        glue, notch = (x_tip, L), (0.0, x_tip)
    cfg["upper"] = {"regions": [
        {"x": list(glue), "layers": [_ly(ad)] + upper},
        {"x": list(notch), "y0": ad_t, "layers": upper},
    ]}
    cfg["lower"] = {"regions": [{"x": [0.0, L], "layers": lower}]}
    # 裂尖放松段（构建器 NTIED / CZM 内聚段末端，原 RUN_TIP_LEN 语义）
    cfg["_relax_len"] = float(g["tip_len"]) if g["tip_len"] else 0.05
    # 网格过渡硬点（仅影响列位，胶接段内偏移）
    cfg["_mesh_relax"] = float(g["relax_len"]) if g["relax_len"] else None
    if not cfg.get("_dx_override"):
        cfg["_x_bands"] = _case_x_bands(g, mode)
    # 叠层材料名集合 → 构建器 REQUIRED_MATERIALS 参数化（随卡/随案例校验）
    case.setdefault("materials",
                    sorted({l["mat"] for l in upper + lower} | {ad["mat"]}))
    # czm_init.stab（如提供）覆盖构建器默认 Damage Stabilization（LC3 微尺度）
    ci = case.get("czm_init") or {}
    if "stab" in ci and "_czm" in cfg:
        cfg["_czm"]["stab"] = float(ci["stab"])
    return cfg


def card_path(case, mat_dir):
    """工况 → 材料卡路径。新链路按 cases.mat_card 直取（0_MAT/）；
    旧链路按 A-D×Dry/Wet 8 卡命名解析。缺失一律报错（不静默跳过）。"""
    if "case_id" in case:
        p = os.path.join(mat_dir, case["card"] + ".inp")
        if not os.path.isfile(p):
            raise FileNotFoundError("材料卡缺失：%s（%s 下应有 %s.inp，"
                                    "见 config cases 表 mat_card 列）"
                                    % (p, mat_dir, case["card"]))
        return p
    p = resolve_card(mat_dir, case["ad_type"], case["moisture"])
    if p is None:
        raise FileNotFoundError("材料卡缺失：MAT_AD_%s_%s.inp"
                                % (case["ad_type"].split("_")[-1],
                                   "Dry" if case["moisture"] == "DRY" else "Wet"))
    return p
