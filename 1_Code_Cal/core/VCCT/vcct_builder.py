# -*- coding: utf-8 -*-
"""参数化生成 D-Cu-XXX-Dry-VCCT 的 Abaqus INP（2D 分层梁，绑定接触 + *Debond/VCCT）。

建模规范（脱敏占位说明：几何 100 mm 体系为历史口径，新体系几何走配置，见
《文献案例定义》；本文件中的硬编码几何将在第 4 步改造为配置读取）：
  几何  总长 100 mm；粘接段 x=0~70（界面待标定，VCCT 仅置于此）；裂缝段 x=70~100
        无 AD 胶：裂缝段上臂自 y=15 μm 起铺层（界面侧形成 AD 缺角/缺口），
        PI 及以上各层位置与粘接段一致、顶面齐平（不再用最外层材料填充）。
        裂尖 x=70，a=25（加载点 x=95）。
        坐标 y=0 = 界面（Cu 顶面/AD 胶底面），上臂向上、下臂向下；上臂按 x 分区铺层。
  网格  ★V2 统一 CPE4R；Y 向 PI_U 7.5 μm 2 层、其余非不锈钢层 3 层、不锈钢 10 层；
        X 向核心区（最薄层 1:10）/ 非核心区（1:20）分区共节点（上下臂共用列位，
        无 *Tie）；缺口处不生成单元并删除其孤立节点。
  加载  DCB：下方耦合点（RP_LOW）全固定，上方耦合点（RP_UP）*Cload 加载
        （力控制，参照归档参考模型）；
        ENF：三点加载（参照归档参考模型，无辊轴）：
        下臂两支点节点直接约束（x=20 全固定 / x=80 竖向简支），
        上臂 x=50 加载节点直接施力（力控制 *Cload 负向 / 位移控制 U2）。
  VCCT  *Initial Conditions 绑定 + *Debond/*Fracture Criterion（BK，η=2），Gc=1e10 占位。
  输出  补齐加载点 RF/U（位移/载荷历史）与 ENRRT（接触输出）。

CAE 导入兼容（历史修复记录）：
  - 不使用 node-based surface（CAE 不支持）：耦合面改单元面；
  - 不使用 *Contact Output 的 MASTER/SLAVE 参数：改 `*Contact Output` 全局写法；
  - 不输出 *Preprint。
"""

import json
import math
import os
import sys
# 公共内核（网格 / 材料卡 / INP 小工具的唯一实现，见 core/v2_builder_common.py）
_HERE = os.path.dirname(os.path.abspath(__file__))
_PARENT = os.path.dirname(_HERE)
if _PARENT not in sys.path:
    sys.path.insert(0, _PARENT)
import v2_builder_common as _bc  # noqa: E402


# ---------------------------------------------------------------------------
# 路径与材料卡：路径全部由主控脚本 run_vcct.py 顶部"路径预设区"经 configure()
# 注入，本文件不写死任何路径（后续改路径只改 run_vcct.py）。
# 材料卡是唯一材料数据源（默认 0_MAT/MAT_Dry.inp，由 run_vcct.py 的
# RUN_MAT_CARD 指定；Wet 工况后续把它指到 MAT_Wet.inp）。
# 单位制：mm – N – MPa – tonne；力按 N/mm（单位宽度，2D 平面应变反力即单位宽度力）。
# ---------------------------------------------------------------------------
PROJECT_ROOT = None
MODEL_ROOT = None
EXAMPLE_DIR = None
_MAT_CARD = None


def configure(project_root=None, model_root=None, example_dir=None, mat_card=None):
    """由主控脚本 run_vcct.py 注入路径（子脚本不写死路径；未注入即报错）。"""
    global PROJECT_ROOT, MODEL_ROOT, EXAMPLE_DIR, _MAT_CARD
    if project_root is not None:
        PROJECT_ROOT = project_root
    if model_root is not None:
        MODEL_ROOT = model_root
    if example_dir is not None:
        EXAMPLE_DIR = example_dir
    if mat_card is not None:
        _MAT_CARD = mat_card

# 材料卡必需材料"名单"（只有名字、无任何数值兜底：卡缺失/缺材料直接报错，
# 避免程序内部兜底值混入模型）。
# ★ 4b：默认名单为旧体系（CU/PI/STRUCT_ADH/STAINLESS+AD）；新体系按案例
# 叠层经 set_required_materials() 注入（v2_cases.apply_case_model 填充
# case["materials"]，v2_vcct._ensure_card 调用）。
REQUIRED_MATERIALS = ["CU", "AD", "PI", "STRUCT_ADH", "STAINLESS"]


def set_required_materials(mats):
    """按当前案例叠层设置材料卡必需材料名单（gen_lock 内、换卡时调用）。"""
    global REQUIRED_MATERIALS
    REQUIRED_MATERIALS = [str(m).upper() for m in (mats or [])] or list(REQUIRED_MATERIALS)


def _load_materials_from_card(path=None):
    """材料卡解析（实现见 v2_builder_common.parse_material_card）。

    卡文件缺失、或缺少任一 REQUIRED_MATERIALS 的 *Elastic 定义 → 直接抛错
    （程序内不保留任何兜底材料参数；卡 3/卡 4 不在本解析范围）。
    """
    p = path or _MAT_CARD
    if not p:
        raise RuntimeError("材料卡路径未配置：请在 run_vcct.py 顶部路径预设区配置 RUN_MAT_CARD")
    if not os.path.isfile(p):
        raise FileNotFoundError("材料卡缺失（程序无内置兜底材料参数）: %s" % p)
    return _bc.parse_material_card(p, REQUIRED_MATERIALS, log=print)


_MATERIALS = None


def materials():
    """材料表（首次访问时从材料卡加载并缓存；卡缺失/缺材料即报错，无兜底值）。"""
    global _MATERIALS
    if _MATERIALS is None:
        _MATERIALS = _load_materials_from_card()
    return _MATERIALS


def __getattr__(name):
    """模块属性兜底：vcct_builder.MATERIALS 触发材料卡加载（CZM 流水线复用此入口）。"""
    if name == "MATERIALS":
        return materials()
    raise AttributeError("vcct_builder 无属性 %r" % name)

# VCCT 界面参数（材料卡 卡 4）
# Gn/Gs/Gt=1e10 为阶段 1 占位值（裂纹不扩展，仅提取裂尖 G → R 曲线定 Gc）；
# 定出 Gc 后回填 G_TARGET_I/G_TARGET_II（占位 0.35 / 0.228）。
VCCT_COMMON = {
    "eta": 2.0,
    "gc_placeholder": 1.0e10,
    "G_TARGET_I": 0.35,      # 占位：DCB R 曲线平台（新体系由 VCCT 阶段实测注入）
    "G_TARGET_II": 0.228,    # 占位：ENF R 曲线平台（同上）
    "roller_r": 2.0,         # ENF 加载端辊轴半径 mm（辊轴直径 4 mm；几何参照归档参考模型）
}


# ---------------------------------------------------------------------------
# ★ V2 网格口径（与 CZM_V4/czm_v3_builder.py 完全一致，两 builder 必须同步）
# Y 向：PI_U 7.5 μm → 2 层；其余非不锈钢层各 3 层；不锈钢 10 层
# X 向：核心区按最薄层 1:10，非核心区 1:20；上下臂共用列位（共节点）
# ---------------------------------------------------------------------------
X_RATIO_CORE = _bc.X_RATIO_CORE
X_RATIO_FAR = _bc.X_RATIO_FAR
X_CORE_BY_TYPE = _bc.X_CORE_BY_TYPE
_L_SS  = _bc.std_layer("STAINLESS", 3.0)      # 10 层（0.3 mm/层）
_L_STR = _bc.std_layer("STRUCT_ADH", 0.08)    # 3 层
_L_PI_U = _bc.std_layer("PI", 0.0075)         # ★ 2 层（界面侧薄 PI，3.75 μm）
_L_PI_L = _bc.std_layer("PI", 0.012)          # 3 层
_L_CU   = _bc.std_layer("CU", 0.010)          # 3 层
_L_AD   = _bc.std_layer("AD", 0.015)          # 3 层

# 裂缝段无 AD：自 y = AD 厚度起铺 PI，界面侧形成 15 μm 缺口（缺角），
# 上方各层 y 位置与粘接段一致，顶面齐平。
_Y_CRACK = _L_AD["t"]

_ARM_LOWER = {"regions": [{"x": [0.0, 100.0], "layers": [_L_CU, _L_PI_L, _L_STR, _L_SS]}]}

# 加载控制：VCCT 用力控制（参照归档参考模型：下方耦合点固定，
# 上方耦合点 *Cload 加载）。力取试验 P–δ 曲线峰值载荷/宽度（N/mm）的三试件均值，
# 由流水线 test 阶段注入；下列为历史体系缺省占位值【占位：新体系随配置更新】。
_F_DCB_MEAN = 14.09
_F_ENF_MEAN = 174.11

MODELS = {
    "D-Cu-DCB-Dry-VCCT": {
        "type": "DCB",
        "L": 100.0,
        "x_bond": 70.0,                  # 粘接段 0~70；裂尖 x=70（a=25）
        "x_load": 95.0,                  # 加载点（加载区中心）
        "w_load": 10.0,                  # 加载作用区宽 10 mm（x=90~100）
        "upper": {"regions": [
            {"x": [0.0, 70.0],  "layers": [_L_AD, _L_PI_U, _L_STR, _L_SS]},   # 粘接段含 AD
            {"x": [70.0, 100.0], "y0": _Y_CRACK,                            # 裂缝段无 AD（缺口）
             "layers": [_L_PI_U, _L_STR, _L_SS]},
        ]},
        "lower": _ARM_LOWER,
        "bc": {
            "control": "force",
            "force": _F_DCB_MEAN,        # 上方 RP 向上拉 P (N/mm)，下方 RP 固定（实测峰值均值）
            "disp": 0.5,                 # 位移控制备选：上方 RP 张开量 δ (mm)
        },
        "static": {"dt0": 0.01, "t_total": 1.0, "dt_min": 1e-5, "dt_max": 0.05,
                   "inc": 1000},
        "mu": 0.1,                       # 裂缝段接触摩擦
        "element": "CPE4R",
    },

    "D-Cu-ENF-Dry-VCCT": {
        "type": "ENF",
        "L": 100.0,
        "x_bond": 70.0,
        "x_support_L": 20.0,             # 支撑辊
        "x_support_R": 80.0,             # 跨距 60 mm 对称布置
        "x_load": 50.0,                  # 加载点（跨中，上臂顶面节点直接施力）
        "upper": {"regions": [
            {"x": [0.0, 70.0],  "layers": [_L_AD, _L_PI_U, _L_STR, _L_SS]},
            {"x": [70.0, 100.0], "y0": _Y_CRACK,
             "layers": [_L_PI_U, _L_STR, _L_SS]},
        ]},
        "lower": _ARM_LOWER,
        "bc": {
            "control": "force",
            "force": -_F_ENF_MEAN,       # 压头向下压 P (N/mm)（实测峰值均值，负=向下）
            "disp": 0.6,                 # 位移控制备选：加载辊下压量 (mm)
        },
        "static": {"dt0": 0.01, "t_total": 1.0, "dt_min": 1e-5, "dt_max": 0.05,
                   "inc": 1000,
                   "stabilize": 2e-4, "allsdtol": 0.05},   # Step-1 接触建立步的自动稳定
        "mu": 0.1,
        "element": "CPE4R",
    },
}

# ---------------------------------------------------------------------------
# 阶段 1 工况批量参数（实测 P–δ–a 数据到位后在此登记）
# 每个工况：按实测裂纹长度改粘接段/裂尖位置、施加实测载荷，提取裂尖 G → R 曲线。
# ---------------------------------------------------------------------------
TEST_CASES = {
    # "DCB": [
    #     {"name": "D-Cu-DCB-Dry-VCCT_T01", "x_bond": 70.0, "force": 14.09, "P_meas": 14.09},
    # ],
    # "ENF": [
    #     {"name": "D-Cu-ENF-Dry-VCCT_T01", "x_bond": 65.0, "force": -174.11, "P_meas": 174.11},
    # ],
}


def model_dir(model_name):
    return os.path.join(MODEL_ROOT, model_name)


def make_model_config(model_name, **overrides):
    """深拷贝模型配置并应用覆盖项（x_bond/disp/force/output_every_n 等按工况微调）。

    overrides 值为 None 时忽略；以 "_" 开头的键直接写入（内部参数）。
    """
    import copy
    cfg = copy.deepcopy(MODELS[model_name])
    cfg["name"] = model_name
    for key, val in overrides.items():
        if val is None:
            continue
        if key.startswith("_"):
            cfg[key] = val
        elif key in cfg:
            cfg[key] = val
    return cfg

RP_ID0 = 900001        # 装配级参考点节点编号起点


# ---------------------------------------------------------------------------
# 网格算法 / 输出小工具 / 材料卡数值解析：统一由 v2_builder_common 提供
# （V2 起两个 builder 不再各存一份；改网格规则只改 v2_builder_common.py）
# ---------------------------------------------------------------------------
_num = _bc.num
_card_lines = _bc.card_lines
_inp_num = _bc.inp_num
_region_spans = _bc.region_spans
_union_levels = _bc.union_levels
_columns = _bc.columns_uniform
_columns_v2 = _bc.columns_v2
_bands_columns = _bc.bands_columns
_thin_layer = _bc.thin_layer
_build_arm = _bc.build_arm
_outer_node_at = _bc.outer_node_at
_emit_chunk = _bc.emit_chunk
_emit_elset = _bc.emit_elset

def build_and_write(cfg, out_dir=None):
    """生成并写出 INP + meta.json，返回 (inp_path, meta)。"""
    text, meta = build_model(cfg)
    return _bc.write_model_files(cfg, text, meta, out_dir or model_dir(cfg["name"]))

def build_model(cfg):
    """构建模型，返回 (inp_text, meta)。"""
    # ★ V2 网格优先级：_dx_override（V1 均匀对照）> _x_bands（分段表）> core/far 两档。
    # _x_bands 与 CZM builder 可各配一套（VCCT/CZM 网格允许不同）。
    t_min = _thin_layer(cfg)
    dx_core = t_min * X_RATIO_CORE
    dx_far = t_min * X_RATIO_FAR
    dx_override = cfg.get("_dx_override")
    x_bands = cfg.get("_x_bands")
    if dx_override:
        dx = float(dx_override)
        x_core_used = None
        cols, hard_idx = _columns(cfg, dx)
    elif x_bands:
        x_core_used = None
        cols, hard_idx = _bands_columns(cfg, [tuple(b) for b in x_bands])
        dx = min(b - a for a, b in zip(cols[:-1], cols[1:])) if len(cols) > 1 else 1.0
    else:
        x_core_used = [float(v) for v in
                       (cfg.get("_x_core") or X_CORE_BY_TYPE[cfg["type"]])]
        cols, hard_idx = _columns_v2(cfg, dx_core, dx_far, x_core_used)
        dx = dx_core
    ncols = len(cols)
    if ncols > 1:
        dx_min = min(b - a for a, b in zip(cols[:-1], cols[1:]))
        dx_max = max(b - a for a, b in zip(cols[:-1], cols[1:]))
    else:
        dx_min = dx_max = dx

    up = _build_arm(cfg["upper"], cfg, dx, cols, True)
    lo = _build_arm(cfg["lower"], cfg, dx, cols, False)
    H_up, H_lo = up["H"], lo["H"]

    x_bond = cfg["x_bond"]
    # NTIED 端部放松固定长度：绑定段末端 x_bond 起向左放松 _relax_len 长度不参与
    # tie（替代原"去除最右 3 个节点"的做法，放松长度由 run_vcct.py 的 RUN_RELAX_LEN
    # 注入 cfg["_relax_len"]）。起裂前沿后退固定长度，便于 VCCT 从自由边界起裂。
    # slave 必须取上臂：tie 只消除 slave 节点自由度；若 tie 下臂则上臂成为
    # 无约束悬浮体（压头下压时穿透下臂，接触过盈发散）。
    relax = cfg.get("_relax_len")
    if relax is None:
        raise ValueError("缺少 _relax_len（NTIED 端部放松长度 mm）："
                         "请在 run_vcct.py 预设区配置 RUN_RELAX_LEN")
    relax = float(relax)
    # ENF 粘接段朝向（_bond_side：left=粘接段在左（现行约定）/right=在右，
    # 由 v2_cases 朝向规则注入；DCB 恒 left）。NTIED = 粘接段内参与绑定的
    # 界面节点（放松段在裂缝侧末端让出 _relax_len）。
    bond_right = cfg.get("_bond_side", "left") == "right"
    if bond_right:
        ntied = [lbl for lbl in up["nsets"]["IF_NODES"]
                 if up["nodes"][lbl - 1][0] >= x_bond + relax - 1e-6]
    else:
        ntied = [lbl for lbl in up["nsets"]["IF_NODES"]
                 if up["nodes"][lbl - 1][0] <= x_bond - relax + 1e-6]
    ntied = sorted(ntied, key=lambda l: up["nodes"][l - 1][0])
    if not ntied:
        raise ValueError("NTIED 放松长度 %g mm 过大：绑定段已无剩余绑定节点" % relax)
    # 实际起裂前沿（= 裂缝侧最边上的 tied 节点 x）
    x_front = (up["nodes"][ntied[0] - 1][0] if bond_right
               else up["nodes"][ntied[-1] - 1][0])

    eta = VCCT_COMMON["eta"]
    gc = VCCT_COMMON["gc_placeholder"]
    etype = cfg["element"]
    st = cfg["static"]
    is_enf = cfg["type"] == "ENF"

    # 参考点 / 三点加载节点位置（ENF 无辊轴：下臂支点 + 上臂加载节点，参照参考模型）
    if not is_enf:
        rps = [("RP_UP", cfg["x_load"], H_up),
               ("RP_LOW", cfg.get("x_fix", cfg["x_load"]), -H_lo)]
    else:
        rps = []
        supL = _outer_node_at(lo, cfg["x_support_L"])
        supR = _outer_node_at(lo, cfg["x_support_R"])
        loadN = _outer_node_at(up, cfg["x_load"])

    # ENF 三点加载辊轴：顶部加载辊轴 + 底部两个支撑辊轴，
    # R2D2 刚性单元整圆离散 + 装配层 RP 刚体（几何参照归档参考模型
    # 的 Part-3/4/5 写法），半径取实际辊轴 2 mm（直径 4 mm，见 VCCT_COMMON.roller_r）；
    # 接触按参考模型 IntProp-2/Int-3~5：μ=0.1 摩擦 + HARD + SURFACE TO SURFACE。
    # 开关在主控 run_vcct.py 的 RUN_ENF_ROLLER。
    # 测点口径：δ 取梁顶加载节点 U2（不变）；辊轴模式下 P 改取支撑辊轴 RP 反力
    # 之和（无辊轴模式仍取梁支点节点反力，两口径可对比）。
    roller = bool(is_enf and cfg.get("_roller"))
    roller_r = float(VCCT_COMMON.get("roller_r", 5.0))

    lines = []
    ap = lines.append

    ap("*Heading")
    ap("** Job name: %s  Model name: %s" % (cfg["name"], cfg["name"]))
    ap("** Generated by: vcct_builder.py (core/VCCT)")
    ap("** Geometry per doc 04 sections 4-5: L=100, bond 0-70 (VCCT), crack 70-100,")
    ap("**   interface y=0, upper/lower arms layered; DCB pull at x=90-100;")
    if is_enf:
        ap("**   ENF 3-point loading: supports x=%g/%g, load at x=%g (%s)"
           % (cfg["x_support_L"], cfg["x_support_R"], cfg["x_load"],
              "rigid load roller R=%g mm" % roller_r if roller else "no roller"))
    ap("** Units: mm/N/MPa; Gc placeholder = %.3e N/mm (stage-1 G extraction)" % gc)
    ap("**")

    # ---------------- Parts ----------------
    parts = [("Part-1", up, "up_surf"), ("Part-2", lo, "down_surf")]
    for pname, mesh, surf in parts:
        ap("*Part, name=%s" % pname)
        ap("*Node")
        for k, (x, y) in enumerate(mesh["nodes"], start=1):
            ap("%8d, %15.7g, %15.7g" % (k, x, y))
        ap("*Element, type=%s" % etype)
        for k, e in enumerate(mesh["elements"], start=1):
            ap("%8d, %6d, %6d, %6d, %6d" % (k, e[0], e[1], e[2], e[3]))
        for name, labels in sorted(mesh["nsets"].items()):
            ap("*Nset, nset=%s" % name)
            _emit_chunk(ap, labels)
        for name, labels in sorted(mesh["elsets"].items()):
            ap("*Elset, elset=%s" % name)
            _emit_chunk(ap, labels)
        # 界面面（接触/绑定）；上臂可能含缺口两侧两段单元 → 自动选 generate 或列表
        _emit_elset(ap, "_%s" % surf, mesh["iface_el_ids"])
        ap("*Surface, type=ELEMENT, name=%s" % surf)
        ap("_%s, %s" % (surf, mesh["iface_face"]))
        # 最外侧面（DCB 耦合基础；ENF 三点加载节点取自该面行）
        _emit_elset(ap, "_OUT_FACE", mesh["outer_el_ids"])
        ap("*Surface, type=ELEMENT, name=OUT_FACE")
        ap("_OUT_FACE, %s" % mesh["outer_face"])
        if cfg["type"] == "DCB":
            ap("*Elset, elset=_LOAD_SURF")
            _emit_chunk(ap, mesh["elsets"]["LOAD_ELS"])
            ap("*Surface, type=ELEMENT, name=%s" % ("LOAD_TOP" if pname == "Part-1" else "LOAD_BOT"))
            ap("_LOAD_SURF, %s" % mesh["outer_face"])
            x_fix = cfg.get("x_fix")
            if (pname == "Part-2" and x_fix is not None
                    and abs(float(x_fix) - float(cfg["x_load"])) > 1e-9):
                # 约束点与加载点不同 x：下臂单独建约束耦合面
                ap("*Elset, elset=_FIX_SURF")
                _emit_chunk(ap, mesh["elsets"]["FIX_ELS"])
                ap("*Surface, type=ELEMENT, name=FIX_BOT")
                ap("_FIX_SURF, %s" % mesh["outer_face"])
        ap("*Elset, elset=SOLID_ELS, generate")
        ap("1, %d,      1" % len(mesh["elements"]))
        for m in sorted(mesh["elsets"].keys()):
            if m.startswith("MAT_"):
                ap("*Solid Section, elset=%s, material=%s" % (m, m[4:]))
                ap(",")
        ap("*End Part")
        ap("**")

    # ENF 辊轴 Part（严格按当前口径 = 归档参考模型
    # 的 Part-3/4/5 写法）：R2D2 刚性单元离散整圆——157 节点/157 单元闭合成环、
    # 逆时针遍历、起始角与参考模型一致（-81.87°，节点 1 在 (0.7071, -4.9497)·R/5），
    # 半径按实际辊轴 roller_r 缩放。Part 内不含 Nset/Surface：RP 为装配层独立
    # 节点（位于辊轴中心），刚体面在装配层用 elset+*Surface(ELEMENT, SNEG) 定义。
    # （弃用此前的解析刚体面方案：2D 解析面法向 = 行进方向顺时针 90°，方向极易
    # 弄反，反了则求解第 1 增量即报 40+ mm"严重过盈"发散——datacheck 查不出。）
    if roller:
        n_seg = 157                       # 参考模型每辊轴的 R2D2 单元数
        th0 = math.atan2(-4.94974756 / 5.0, 0.707106769 / 5.0)   # 参考模型起始角
        for rname in ("ROLLER", "ROLLER_SUP_L", "ROLLER_SUP_R"):
            ap("** ---- 辊轴 %s（R2D2 刚性单元整圆，R=%g mm，157 段）----" % (rname, roller_r))
            ap("*Part, name=%s" % rname)
            ap("*Node")
            for k in range(n_seg):
                th = th0 + 2.0 * math.pi * k / n_seg
                ap("%6d, %15.7g, %15.7g" % (k + 1, roller_r * math.cos(th),
                                            roller_r * math.sin(th)))
            ap("*Element, type=R2D2")
            for k in range(1, n_seg + 1):
                ap("%5d, %5d, %5d" % (k, k, k % n_seg + 1))
            ap("*End Part")
            ap("**")

    # ---------------- Assembly ----------------
    ap("*Assembly, name=Assembly")
    for pname, _m, _s in parts:
        ap("*Instance, name=%s-1, part=%s" % (pname, pname))
        ap("*End Instance")
    if roller:
        # 实例平移就位：辊轴 Part 的圆心在局部原点，实例中心 = 辊轴中心
        # （同参考模型 Part-3/4/5 的实例放置方式）
        ap("*Instance, name=ROLLER-1, part=ROLLER")
        ap("%g, %g,      0." % (cfg["x_load"], H_up + roller_r))
        ap("*End Instance")
        for rname, sx in (("ROLLER_SUP_L", cfg["x_support_L"]),
                          ("ROLLER_SUP_R", cfg["x_support_R"])):
            ap("*Instance, name=%s-1, part=%s" % (rname, rname))
            ap("%g, %g,      0." % (sx, -H_lo - roller_r))
            ap("*End Instance")
        # RP：装配层独立节点，位于各辊轴中心（同参考模型装配 *Node 1/2/3；
        # 加载辊轴 RP=1，支撑辊轴 RP=2/3），BC/加载/历史输出/提取统一经 RP nset
        ap("*Node")
        ap("      1, %15.7g, %15.7g,      0." % (cfg["x_load"], H_up + roller_r))
        ap("*Node")
        ap("      2, %15.7g, %15.7g,      0." % (cfg["x_support_L"], -H_lo - roller_r))
        ap("*Node")
        ap("      3, %15.7g, %15.7g,      0." % (cfg["x_support_R"], -H_lo - roller_r))
        ap("*Nset, nset=RP_LOAD")
        ap("      1,")
        ap("*Nset, nset=RP_SUP_L")
        ap("      2,")
        ap("*Nset, nset=RP_SUP_R")
        ap("      3,")
        # 刚体化：ref node + elset（同参考模型 *Rigid Body, ref node=_PickedSet5x,
        # elset=_PickedSet5x 的用法），不解析面
        for ename, iname, rnset in (("EL_ROLLER", "ROLLER-1", "RP_LOAD"),
                                    ("EL_ROLLER_SL", "ROLLER_SUP_L-1", "RP_SUP_L"),
                                    ("EL_ROLLER_SR", "ROLLER_SUP_R-1", "RP_SUP_R")):
            ap("*Elset, elset=%s, instance=%s, generate" % (ename, iname))
            ap("      1,    157,       1")
        ap("*Rigid Body, ref node=RP_LOAD, elset=EL_ROLLER")
        ap("*Rigid Body, ref node=RP_SUP_L, elset=EL_ROLLER_SL")
        ap("*Rigid Body, ref node=RP_SUP_R, elset=EL_ROLLER_SR")
        # 辊轴刚体接触面（element-based，SNEG=圆外侧，同参考模型
        # _PickedSurf45/47/49 的 elset+SNEG 定义方式）
        for sname, iname in (("ROLLER_SURF", "ROLLER-1"),
                             ("ROLLER_SURF_SL", "ROLLER_SUP_L-1"),
                             ("ROLLER_SURF_SR", "ROLLER_SUP_R-1")):
            ap("*Elset, elset=_%s_ELS, internal, instance=%s, generate" % (sname, iname))
            ap("      1,    157,       1")
            ap("*Surface, type=ELEMENT, name=%s" % sname)
            ap("_%s_ELS, SNEG" % sname)
    rp_id = {}
    if not is_enf:
        ap("*Node")
        for k, (nm, x, y) in enumerate(rps):
            rid = RP_ID0 + k
            rp_id[nm] = rid
            ap("%8d, %15.7g, %15.7g,      0." % (rid, x, y))
        for nm, _x, _y in rps:
            ap("*Nset, nset=%s" % nm)
            ap("%8d," % rp_id[nm])

    # NTIED 取自上臂界面节点（tie slave=上臂），节点号必须在上臂 part 内解释
    ap("*Nset, nset=NTIED, instance=Part-1-1")
    _emit_chunk(ap, ntied)

    if not is_enf:
        # DCB：RP + 分布耦合到端部加载区（单元面，CAE 可读）；
        # 约束点（RP_LOW，geometry.dcb_fix_x）与加载点不同 x 时耦合到 FIX_BOT
        x_fix = cfg.get("x_fix")
        low_surf = ("Part-2-1.FIX_BOT"
                    if x_fix is not None and abs(float(x_fix) - float(cfg["x_load"])) > 1e-9
                    else "Part-2-1.LOAD_BOT")
        ap("** DCB: distributing coupling to end load region (element face)")
        ap("*Coupling, constraint name=CPL_UP, ref node=RP_UP, surface=Part-1-1.LOAD_TOP")
        ap("*Distributing")
        ap("1, 1")
        ap("2, 2")
        ap("*Coupling, constraint name=CPL_LOW, ref node=RP_LOW, surface=%s" % low_surf)
        ap("*Distributing")
        ap("1, 1")
        ap("2, 2")
    else:
        # ENF 三点加载测点（参照参考模型 Set-4/Set-5/m_Set-2）：辊轴模式下 P 仍由
        # 支座反力测得、δ 仍取梁顶加载节点 U2（提取口径不变，便于辊轴有无对比）
        ap("** ENF: 3-point loading node sets")
        ap("*Nset, nset=LOAD_NODES, instance=Part-1-1")
        ap("%8d," % loadN)
        ap("*Nset, nset=SUPPORT_L_NODES, instance=Part-2-1")
        ap("%8d," % supL)
        ap("*Nset, nset=SUPPORT_R_NODES, instance=Part-2-1")
        ap("%8d," % supR)
    ap("*End Assembly")
    ap("**")

    # ---------------- 材料 / 接触 ----------------
    ap("** MATERIALS")
    used = sorted({e[4] for e in up["elements"]} | {e[4] for e in lo["elements"]})
    mats = materials()
    for m in used:
        mat = mats[m]
        ap("*Material, name=%s" % m)
        ap("*Elastic")
        ap("%s, %g" % (_inp_num(mat["E"]), mat["nu"]))
        ap("*Density")
        ap(" %g," % mat["rho"])
    ap("**")
    ap("** INTERACTION PROPERTIES")
    ap("*Surface Interaction, name=INT_VCCT")
    ap("1.,")
    if cfg["mu"] > 0:
        ap("*Friction")
        ap(" %g," % cfg["mu"])
    if roller:
        # 辊轴-板接触：严格按归档参考模型的
        # IntProp-2：μ=0.1 摩擦（slip tolerance=0.005）+ HARD 硬接触
        ap("*Surface Interaction, name=INT_ROLLER")
        ap("1.,")
        ap("*Friction, slip tolerance=0.005")
        ap(" 0.1,")
        ap("*Surface Behavior, pressure-overclosure=HARD")
    ap("**")
    ap("** BOUNDARY CONDITIONS (permanent)")
    if not is_enf:
        ap("*Boundary")
        # 参照参考模型 VCCT_DCB.inp：下方耦合点全固定，仅上方耦合点加载
        ap("RP_LOW, 1, 1")
        ap("RP_LOW, 2, 2")
    else:
        if not roller:
            ap("*Boundary")
            # 三点加载（参照参考模型 Set-4/Set-5）：左支点全固定（水平定位+竖向支承），
            # 右支点简支（仅竖向）；上臂水平自由度经粘接段 tie 传递至下臂，无需另行约束
            ap("SUPPORT_L_NODES, 1, 2")
            ap("SUPPORT_R_NODES, 2, 2")
        else:
            # 辊轴模式：竖向支承经支撑辊轴接触传递 → 支撑辊轴 RP 全固定；
            # 梁的刚体水平平移由左支点梁节点 U1 约束消除（等效真实装置的
            # "固定铰支+滚动辊轴"；辊轴 μ=0.1 摩擦亦提供部分切向约束）
            ap("*Boundary")
            ap("RP_SUP_L, 1, 2")
            ap("RP_SUP_L, 6, 6")
            ap("RP_SUP_R, 1, 2")
            ap("RP_SUP_R, 6, 6")
            ap("SUPPORT_L_NODES, 1, 1")
            # 加载辊轴 RP：水平定位 + 转动约束（摩擦切向力小，扭矩可忽略），U2 留给加载
            ap("RP_LOAD, 1, 1")
            ap("RP_LOAD, 6, 6")
    ap("**")
    ap("** INTERACTIONS")
    ap("*Contact Pair, interaction=INT_VCCT, small sliding, adjust=0.0")
    ap("Part-1-1.up_surf, Part-2-1.down_surf")     # slave=上臂界面（tie 侧），master=下臂
    ap("*Initial Conditions, type=CONTACT")
    ap("Part-1-1.up_surf, Part-2-1.down_surf, NTIED")
    if roller:
        # 辊轴接触对：严格按参考模型 Int-3~5 的类型 type=SURFACE TO SURFACE，
        # slave=梁面（变形体）在前、master=辊轴刚体面（R2D2 单元面 SNEG）在后；
        # 有限滑动（参考辊轴对无 small sliding）。
        # adjust=0.001：R2D2 整圆离散在切点处是弦而非弧，梁面节点与弦的初始
        # 间隙 ≈ R(1-cos(π/157)) ≈ 0.4 μm。本模型力控制加载（Cload 在辊轴 RP），
        # 若接触初始开放，RP 的 U2 无刚度即奇异、解冻结为 0、SDI 永不触发
        # （dx=0.5 实测死锁）；参考模型位移控制无此问题。adjust 把初始间隙
        # 合上使接触从第 1 迭代即闭合，几何修正 ≤1 μm 可忽略。
        ap("** load roller contact")
        ap("*Contact Pair, interaction=INT_ROLLER, type=SURFACE TO SURFACE, adjust=0.001")
        ap("Part-1-1.OUT_FACE, ROLLER_SURF")
        ap("** support roller contacts")
        ap("*Contact Pair, interaction=INT_ROLLER, type=SURFACE TO SURFACE, adjust=0.001")
        ap("Part-2-1.OUT_FACE, ROLLER_SURF_SL")
        ap("*Contact Pair, interaction=INT_ROLLER, type=SURFACE TO SURFACE, adjust=0.001")
        ap("Part-2-1.OUT_FACE, ROLLER_SURF_SR")
    ap("** ----------------------------------------------------------------")

    def _output_requests():
        ap("**")
        ap("** OUTPUT REQUESTS (RP U2/RF2 历史 + ENRRT 场)")
        freq = cfg.get("output_every_n")
        if freq:                                       # 每 n 个增量步输出
            ap("*Output, field, frequency=%d" % int(freq))
        else:
            ap("*Output, field, time interval=%g" % cfg.get("field_int", 0.1))
        ap("*Node Output")
        ap("RF, U")
        for pname in ("Part-1", "Part-2"):
            ap("*Element Output, directions=YES, elset=%s-1.SOLID_ELS" % pname)
            ap("E, S, NFORC")   # NFORC：内力等效节点力（bonded 节点 RF 输出为 0，VCCT 提取用它）
        ap("*Contact Output")
        ap("CDISP, CSTRESS, ENRRT")
        ap("**")
        if freq:
            ap("*Output, history, variable=PRESELECT, frequency=%d" % int(freq))
            ap("*Output, history, frequency=%d" % int(freq))
        else:
            ap("*Output, history, variable=PRESELECT, time interval=%g"
               % cfg.get("field_int", 0.1))
            ap("*Output, history, time interval=%g" % cfg.get("hist_int", 0.05))
        for nm, _x, _y in rps:
            ap("*Node Output, nset=%s" % nm)
            ap("U2, RF2")
        if is_enf:
            if roller:
                # 辊轴模式：δ 取梁顶加载节点 U2（不变）；P 改由支撑辊轴 RP 反力
                # 测得（梁支点竖向支承经接触传递，节点 RF2 不再含支反力）
                ap("*Node Output, nset=LOAD_NODES")
                ap("U2, RF2")
                for nm in ("RP_LOAD", "RP_SUP_L", "RP_SUP_R"):
                    ap("*Node Output, nset=%s" % nm)
                    ap("U2, RF2")
            else:
                for setname in ("LOAD_NODES", "SUPPORT_L_NODES", "SUPPORT_R_NODES"):
                    ap("*Node Output, nset=%s" % setname)
                    ap("U2, RF2")

    def _apply_load(frac):
        """按比例 frac 施加载荷（单步加载 frac=1；保留 frac 供多步方案复用）。"""
        if cfg["bc"]["control"] == "disp":
            if not is_enf:
                # DCB：下方 RP 固定，上方 RP 张开 δ（载荷比 = 位移比）
                ap("*Boundary")
                ap("RP_UP, 2, 2, %g" % (cfg["bc"]["disp"] * frac))
            elif roller:
                # ENF 位移控制（辊轴）：加载辊轴 RP 下压（负向 U2）
                ap("*Boundary")
                ap("RP_LOAD, 2, 2, %g" % (-cfg["bc"]["disp"] * frac))
            else:
                # ENF 位移控制：加载节点直接下压（负向 U2）
                ap("*Boundary")
                ap("LOAD_NODES, 2, 2, %g" % (-cfg["bc"]["disp"] * frac))
        else:
            if not is_enf:
                # DCB 力控制（参照参考模型）：仅上方 RP 施加集中力 P (N/mm)
                ap("*Cload")
                ap("RP_UP, 2, %g" % (cfg["bc"]["force"] * frac))
            elif roller:
                # ENF 力控制（辊轴）：加载辊轴 RP 施加集中力 P（负=向下压）
                ap("*Cload")
                ap("RP_LOAD, 2, %g" % (cfg["bc"]["force"] * frac))
            else:
                # ENF 力控制：加载节点直接施加集中力 P（负=向下压）
                ap("*Cload")
                ap("LOAD_NODES, 2, %g" % (cfg["bc"]["force"] * frac))

    def _debond_vcct():
        ap("*Debond, slave=Part-1-1.up_surf, master=Part-2-1.down_surf,"
           " debonding force=STEP, frequency=1")
        ap("*Fracture Criterion, type=VCCT, mixed mode behavior=BK, normal direction=MTS")
        ap(" %g, %g, %g, %g" % (gc, gc, gc, eta))

    # 单步加载（当前口径 ENF 按一步计算）：原 ENF 拆两步是为"先以 5%
    # 载荷建立接触"，但该步的帧对 G 无物理意义、让提取白读 1/3 帧，且粘接段
    # tie 已约束上臂、裂缝段初始间隙 15 μm 无过盈，单步收敛与 CZM ENF 一致。
    ap("** STEP: Step-1")
    ap("*Step, name=Step-1, nlgeom=YES, inc=%d" % st["inc"])
    if is_enf:
        # ENF 为接触型问题：辊轴切点单节点接触 + 裂面接触，力控制下切点开合
        # 抖动（SDI）会使辊轴 RP U2 无刚度而奇异（dx=0.5 实测 inc4-5 一路削减
        # 至 dt_min=1e-5 中止）。与参考模型 *Static, stabilize（factor=0.001,
        # allsdtol=0）同思路启用自动稳定；参数沿用 MODELS 保留值（2e-4/0.05，
        # allsdtol 有能耗上限，比参考的 0 更稳）；DCB 无辊轴接触不启用。
        ap("*Static, stabilize=%g, allsdtol=%g"
           % (st.get("stabilize", 2e-4), st.get("allsdtol", 0.05)))
    else:
        ap("*Static")
    ap("%g, %g, %g, %g" % (st["dt0"], st["t_total"], st["dt_min"], st["dt_max"]))
    ap("** LOADS (%s control)" % cfg["bc"]["control"])
    _apply_load(1.0)
    _output_requests()
    _debond_vcct()
    ap("*End Step")

    meta = {
        "name": cfg["name"], "type": cfg["type"],
        "L": cfg["L"], "x_bond": x_bond, "tip_x": x_front,
        # 粘接段朝向（ENF 朝向规则注入；DCB 恒 left）——提取器前沿/后方配对方向
        "bond_side": cfg.get("_bond_side", "left"),
        # 起裂前沿（NTIED 端部放松 RUN_RELAX_LEN 长度后的实际裂尖）：
        # DCB：前沿到加载点距离；ENF：前沿到支座距离（R 曲线横轴用）
        "a0": (cfg["x_load"] - x_front) if not is_enf else (x_front - cfg["x_support_L"]),
        "dx": dx, "ncols": ncols,
        "mesh_rule": (
            ("V2 分段表 %s（最薄层 %.4g mm）"
             % ("; ".join("%g~%g 1:%g" % (b[0], b[1], b[2]) for b in x_bands),
                _thin_layer(cfg)))
            if x_bands else
            ("V2 分区共节点（核心 1:%g / 远场 1:%g，最薄层 %.4g mm）"
             % (X_RATIO_CORE, X_RATIO_FAR, _thin_layer(cfg)))),
        "dx_core": dx_core, "dx_far": dx_far,
        "x_bands": [list(b) for b in x_bands] if x_bands else None,
        "dx_min": dx_min, "dx_max": dx_max, "x_core": x_core_used,
        "n_nodes": len(up["nodes"]) + len(lo["nodes"]) + len(rps),
        "n_elements": len(up["elements"]) + len(lo["elements"]),
        "n_tied_nodes": len(ntied),
        "relax_len": relax,
        "roller": roller,
        "roller_r": roller_r if roller else None,
        "H_upper": H_up, "H_lower": H_lo,
        # 裂缝段缺失层缺口厚度（上臂分区 y0 的最大值；0 = 无缺口）
        "crack_gap_mm": max(float(r.get("y0", 0.0)) for r in cfg["upper"]["regions"]),
        # 厚度方向实际单元厚度（去重），用于核对网格均匀性
        "row_dy_upper_mm": sorted(set(round(up["levels"][k + 1] - up["levels"][k], 9)
                                      for k in range(len(up["levels"]) - 1))),
        "row_dy_lower_mm": sorted(set(round(lo["levels"][k + 1] - lo["levels"][k], 9)
                                      for k in range(len(lo["levels"]) - 1))),
        "mu": cfg["mu"],
        "control": cfg["bc"]["control"],
        "disp": cfg["bc"].get("disp"), "force": cfg["bc"].get("force"),
        "gc_placeholder": gc, "eta": eta,
        "hard_cols": [cols[i] for i in hard_idx],
        "materials": used,
        "rps": dict((nm, [x, y]) for nm, x, y in rps),
        # ENF 三点加载历史输出节点（无 RP）：name -> (instance, 节点号)；DCB 为空
        # 辊轴模式 SUP_* 取装配层 RP 节点号（辊轴 RP 是装配 *Node 1/2/3，
        # ODB 历史区按 "Node ASSEMBLY.<节点号>" 命名；若填梁节点号则提取
        # 候选键匹配不上、P–δ 序列交为空集 → 力-位移数据全空，历史批次实测）
        "history_sets": ({"LOAD": ("Part-1-1", loadN),
                          "SUP_L": (("ASSEMBLY", 2) if roller else ("Part-2-1", supL)),
                          "SUP_R": (("ASSEMBLY", 3) if roller else ("Part-2-1", supR))}
                         if is_enf else {}),
        "history_setnames": ({"LOAD": "LOAD_NODES",
                              "SUP_L": "RP_SUP_L" if roller else "SUPPORT_L_NODES",
                              "SUP_R": "RP_SUP_R" if roller else "SUPPORT_R_NODES"}
                             if is_enf else {}),
        "rp_labels": (dict((nm, RP_ID0 + k) for k, (nm, _x, _y) in enumerate(rps))
                      if not is_enf else {}),
        "rp_instances": {},
        "rollers": ([{"name": "ROLLER-1", "role": "load", "x": cfg["x_load"],
                      "y": H_up + roller_r, "r": roller_r}] +
                    [{"name": rn + "-1", "role": "support",
                      "x": sx, "y": -H_lo - roller_r, "r": roller_r}
                     for rn, sx in (("ROLLER_SUP_L", cfg["x_support_L"]),
                                    ("ROLLER_SUP_R", cfg["x_support_R"]))] if roller else []),
    }
    return "\n".join(lines) + "\n", meta


def _inp_num(v):
    """INP 材料参数写出（6 位有效数字，与历史 INP 口径一致）。

    历史写法 "%g." 只在 E 为整数时合法（1332.）；当 E 为小数（如参数敏感性
    AD×0.8 = 1065.6）时会写出 "1065.6."，Abaqus 视为非法数字 →
    "*Elastic TOO FEW DATA CARDS" / 材料缺失（历史批次实测）。
    这里整数仍写 "1332."（基准 INP 逐字节不变），小数写 "1065.6"。
    """
    s = "%g" % v
    return s if ("." in s or "e" in s.lower()) else s + "."


