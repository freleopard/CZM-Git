# -*- coding: utf-8 -*-
r"""CZM_V3 参数化生成 D-Cu-XXX-Dry-CZM-<轮次> 的 Abaqus INP（2D 分层梁，表面内聚 + 损伤）。

设计原则：**以 VCCT 构建器当前代码设置为基础**（几何/网格/加载/接触
全部对齐 vcct_builder.py 的现行口径），界面处理由"绑定 + VCCT *Debond"换成
"表面内聚接触"（CZM 参数拟合流程阶段 2/3）：

几何/网格（★ V2：分区共节点网格，几何参照归档参考模型；
【占位：本文件硬编码 100 mm 历史几何将在第 4 步改造为配置读取】）：
  总长 L=100；粘接段 x=0~70；裂缝段 x>70 无 AD（上臂自 y=15 μm 起铺层形成缺口）；
  界面 y=0；CPE4R；上下臂共用同一组 x 列位（全模型共节点，无 *Tie）；缺口孤立节点删除。
  Y 向：PI_U 7.5 μm 分 2 层（3.75 μm = 最薄层），其余非不锈钢层各 3 层，不锈钢 10 层
        （0.3 mm/层）；上臂粘接段 18 层 / 裂缝段 15 层 / 下臂 19 层。
  X 向：核心区（开裂路径 + 裂尖 + 加载/支撑辐射区）厚:长 = 1:10（按最薄层）
        → dx = 37.5 μm；非核心区 1:20 → dx = 75 μm；核心区范围见 X_CORE_BY_TYPE，
        硬点（x_bond / 放松段末端 / 加载点与加载区边界 / 支点）精确落点（_columns_v2）。

界面（CZM 化，沿用 VCCT 构建器口径）：
  粘接段 x=0~x_coh（x_coh = x_bond - relax）：*Cohesive Behavior(Kn/Ks/Kt)
      + *Damage Initiation, criterion=MAXS(Tn/Ts/Tt)
      + *Damage Evolution, type=ENERGY(Gc) + *Damage Stabilization(1e-4)；
  放松段 x_coh < x <= x_bond（固定长度 relax，对齐 VCCT 的 NTIED 端部放松——
      起裂前沿 = x_bond - relax_len）：不参与内聚，仅摩擦接触；
  裂缝段 x > x_bond：硬接触 + 摩擦 mu=0.1（初始间隙 15 μm = AD 缺口）；
      FRI 接触对对齐参考模型 INTZPROP-1：从面=下臂界面全长 IFACE_ALL、
      主面=上臂"放松段+裂缝段" CRACK_FACE。

加载（对齐 VCCT 当前口径；CZM 统一位移控制，模型自身出峰值）：
  DCB：RP_LOW 全固定，RP_UP 施加张开 δ（分布耦合到 x=90~100 加载区）；
  ENF：★三辊轴（对齐 VCCT 现行口径 / 归档参考模型）：
       顶部加载辊轴 + 底部两支撑辊轴，R2D2 刚性单元整圆（157 段，R=roller_r=2 mm），
       装配层 RP 刚体（RP_LOAD/RP_SUP_L/RP_SUP_R），INT_ROLLER（μ=0.1 摩擦
       slip tolerance=0.005 + HARD）+ 接触对 type=SURFACE TO SURFACE 有限滑动
       （slave=梁面在前）+ adjust=0.001（合上 R2D2 弦差 ≈0.4 μm 初始间隙）；
       开关 RUN_ENF_ROLLER（False 退回无辊轴三点加载节点口径，可对比）。
       δ 取梁顶 LOAD 节点 U2；★ P 取加载点反力 RF2（无辊轴=LOAD_NODES，
       辊轴=RP_LOAD；2026-11-25 起 P/δ 提取点 = 加载点，支点反力仅诊断）。
  ENF 步：*Static, stabilize=2e-4, allsdtol=0.05（VCCT MODELS 保留值：辊轴切点
       单节点接触 SDI 抖动需自动稳定；DCB 不启用）。*Static 增量参数与 VCCT 一致
       （0.01, 1., 1e-05, 0.05；不再沿用 CZM v1 对参考 Job-ENF-2D-CZM 的 dt_max=0.1）。

材料：全部来自材料卡（RUN_MAT_CARD，0_MAT/MAT_Dry.inp，由 run_czm_v3.py 注入）；
卡缺失/缺 REQUIRED_MATERIALS 之一直接报错，程序内无任何兜底材料参数。

迭代参数（由 run_czm_v3.py 注入 cfg["_czm"]，对应拟合流程阶段 2/3 的顺序标定）：
  DCB 迭代 Tn（Ts=Tt=1e3 锁死，剪切不损伤）；收敛后 Tn 代入 ENF；
  ENF 迭代 Ts=Tt，Tn 固定 = DCB 收敛值（不再用 1e3 固定大值锁死，见 locked_params）；
  Kn/Ks 固定 = E_AD/t、G_AD/t 物理值（不迭代；缩放统一 scale=1.0，
  所有工况统一口径——不同工况用不同刚度缩放会破坏参数可比性）；
  ★ Some：Ks=Kt 计算方法可选（KS_MODE，见 interface_stiffness）；
  Gc 固定 = VCCT 单点峰值法结果
  （GcI=DCB / GcII=ENF，路径由 run_czm_v3.py 的 RUN_VCCT_ROOT 指定）。

输出：加载/支点 U2/RF2 历史（P–δ 曲线）、CSDMG/STATUS/CSTRESS 场、ALLVD/ALLIE 能量历史
（只读自检：ALLVD/(Gc·粘接面积) < 5%、CSDMG 平滑扩展）。
单位制 mm–N–MPa–tonne；力按 N/mm（单位宽度）。
"""

import copy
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
# 路径与材料卡：路径全部由主控脚本 run_czm_v3.py 顶部"路径预设区"经 configure()
# 注入，本文件不写死任何路径（后续改路径只改 run_czm_v3.py）。
# 材料卡是唯一材料数据源（默认 0_MAT/MAT_Dry.inp，由 run_czm_v3.py 的
# RUN_MAT_CARD 指定；Wet 工况后续把它指到 MAT_Wet.inp）。
# 单位制：mm – N – MPa – tonne；力按 N/mm（单位宽度，2D 平面应变反力即单位宽度力）。
# ---------------------------------------------------------------------------
CZM_ROOT = None          # CZM_V3 结果根目录（2_Code_Result/CZM-V2-...）
_MAT_CARD = None


K_SCALE = 1.0   # 界面刚度缩放因子（统一物理值，所有工况一致）
K_SCALE_ENF = None  # ENF 界面刚度缩放因子（None = 沿用 K_SCALE；仅保留兼容注入）。
                # 机理备注（历史批次数值实验）：K×0.1 时剪切方向
                # δ0=Ts/Ks 逼近 δf=2·GcII/Ts（Ts>61 即 δ0>δf，本构不可行），
                # 起裂即单元级 snap；物理值下 δ0/δf=0.10~0.47（Ts=60~130），
                # 软化段完整，可算完。
                # 结论：全部工况统一 E/t 物理值（scale=1.0）。

# ★ Some 接口：Ks=Kt 计算方法（可选）：
#   "modulus_thickness" = 按模量/厚度：Ks=Kt=scale·G_AD/t，G_AD=E/[2(1+ν)]
#                         （V2 原口径，物理剪切刚度）；
#   "equal_kn"          = Ks=Kt 直接等于 Kn（=scale·E_AD/t，界面各向同刚）。
#   Kn 恒为 scale·E_AD/t；由主控 run_some.py 的 RUN_KS_MODE 经 configure 注入。
KS_MODE = "modulus_thickness"


def configure(czm_root=None, mat_card=None, k_scale=None, k_scale_enf=None,
              ks_mode=None):
    """由主控脚本 run_czm_v3.py 注入路径与界面刚度缩放（子脚本不写死路径；未注入即报错）。"""
    global CZM_ROOT, _MAT_CARD, K_SCALE, K_SCALE_ENF, KS_MODE
    if czm_root is not None:
        CZM_ROOT = czm_root
    if mat_card is not None:
        _MAT_CARD = mat_card
    if k_scale is not None:
        if float(k_scale) <= 0:
            raise ValueError("k_scale 必须为正数（界面刚度缩放因子），收到 %r" % (k_scale,))
        K_SCALE = float(k_scale)
    if k_scale_enf is not None:
        if float(k_scale_enf) <= 0:
            raise ValueError("k_scale_enf 必须为正数，收到 %r" % (k_scale_enf,))
        K_SCALE_ENF = float(k_scale_enf)
    if ks_mode is not None:
        if ks_mode not in ("modulus_thickness", "equal_kn"):
            raise ValueError("ks_mode 仅支持 modulus_thickness | equal_kn，收到 %r"
                             % (ks_mode,))
        KS_MODE = ks_mode

# 材料卡必需材料"名单"（只有名字、无任何数值兜底：卡缺失/缺材料直接报错，
# 避免程序内部兜底值混入模型）。
# ★ 4b：默认名单为旧体系；新体系按案例叠层经 set_required_materials() 注入
# （v2_cases.apply_case_model 填充 case["materials"]，v2_czm._ensure_card 调用）。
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
        raise RuntimeError("材料卡路径未配置：请在 run_czm_v3.py 顶部路径预设区配置 RUN_MAT_CARD")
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


def _inp_num(v):
    """INP 材料参数写出（整数写 "1332."，小数写 "446.006"，不带尾点）。

    历史写法 "%g." 只在值为整数时合法；小数（结构胶低温 1993.11 / 高温 446.006）
    会写出 "1993.11."，Abaqus 视为非法 → 输入文件预处理器 4 个 FATAL ERROR
    （历史批次实测，VCCT 侧同类问题已修，本侧同步）。
    """
    s = "%g" % v
    return s if ("." in s or "e" in s.lower()) else s + "."


def __getattr__(name):
    """模块属性兜底：czm_v3_builder.MATERIALS 触发材料卡加载。"""
    if name == "MATERIALS":
        return materials()
    raise AttributeError("czm_v3_builder 无属性 %r" % name)

# ---------------------------------------------------------------------------
# 辊轴参数（以 VCCT 代码设置为基础：VCCT_COMMON.roller_r 原样沿用）
# ---------------------------------------------------------------------------
ROLLER_COMMON = {
    "roller_r": 2.0,         # ENF 辊轴半径 mm（辊轴直径 4 mm；
                             # 几何参照归档参考模型）
    "roller_seg": 157,       # 每辊轴 R2D2 单元数（参考模型整圆离散）
    "mu_roller": 0.1,        # 辊轴-板摩擦（参考模型 IntProp-2）
    "adjust": 0.001,         # 辊轴接触对 adjust：合上 R2D2 弦差初始间隙
                             # ≈ R(1-cos(pi/157)) ≈ 0.4 μm（力/位移控制下
                             # 接触初始开放都会造成 RP 无刚度奇异，实测教训）
}


# ---------------------------------------------------------------------------
# ★ V2 网格口径
# Y 向（全部按显式层数，厚度向均匀）：
#   PI_U 7.5 μm → 2 层（3.75 μm）
#   其余非不锈钢层（AD 15 / PI_L 12 / CU 10 / 结构胶 80 μm）→ 各 3 层
#   不锈钢 3.0 mm → 10 层（300 μm）
#   → 上臂粘接段 18 层、上臂裂缝段 15 层、下臂 19 层（V1 为 69 层/臂）
# X 向（共节点：上/下臂共用同一组列位，无 *Tie）：
#   核心区按"模型内最薄层" aspect 1:10；非核心区 1:20。
#   当前叠层最薄层 = 下臂 CU 10 μm / 3 层 = 3.333 μm（比 PI_U 3.75 μm 更薄），
#   故 dx_core = 33.33 μm、dx_far = 66.67 μm（界面首行单元 aspect ≤ 10/20）。
#   最薄层按各层 t/n_y 动态取 min（换胶/湿度叠层变化时自动跟随）。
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

# 加载控制：CZM 统一位移控制（make_czm_config 内强制 control="disp"）。
# 位移默认值取试验 P–δ 曲线最大位移的均值（run_czm_v3.py 的 RUN_DISP_* 会覆盖）：
#   DCB 试验三条曲线最大位移 ≈ 2 / 1.5 / 1.9 mm → 均值 1.8 mm
#   ENF 试验三条曲线最大位移 ≈ 1 mm 左右 → 均值 1.0 mm
MODELS = {
    "D-Cu-DCB-Dry-CZM": {
        "type": "DCB",
        "L": 100.0,
        "x_bond": 70.0,                  # 粘接段 0~70；名义裂尖 x=70（a=25）
        "x_load": 95.0,                  # 加载点（加载区中心）
        "w_load": 10.0,                  # 加载作用区宽 10 mm（x=90~100）
        "upper": {"regions": [
            {"x": [0.0, 70.0],  "layers": [_L_AD, _L_PI_U, _L_STR, _L_SS]},   # 粘接段含 AD
            {"x": [70.0, 100.0], "y0": _Y_CRACK,                            # 裂缝段无 AD（缺口）
             "layers": [_L_PI_U, _L_STR, _L_SS]},
        ]},
        "lower": _ARM_LOWER,
        "bc": {
            "control": "disp",
            "disp": 1.8,                 # DCB 位移控制总张开量 δ (mm)
        },
        "static": {"dt0": 0.01, "t_total": 1.0, "dt_min": 1e-5, "dt_max": 0.05,
                   "inc": 1000},
        "mu": 0.1,                       # 裂缝段/放松段接触摩擦
        "element": "CPE4R",
    },

    "D-Cu-ENF-Dry-CZM": {
        "type": "ENF",
        "L": 100.0,
        "x_bond": 70.0,
        "x_support_L": 20.0,             # 支撑辊
        "x_support_R": 80.0,             # 跨距 60 mm 对称布置
        "x_load": 50.0,                  # 加载点（跨中）
        "upper": {"regions": [
            {"x": [0.0, 70.0],  "layers": [_L_AD, _L_PI_U, _L_STR, _L_SS]},
            {"x": [70.0, 100.0], "y0": _Y_CRACK,
             "layers": [_L_PI_U, _L_STR, _L_SS]},
        ]},
        "lower": _ARM_LOWER,
        "bc": {
            "control": "disp",
            "disp": 1.0,                 # ENF 位移控制：加载辊 RP 下压量 δ (mm)
        },
        # *Static 参数与 VCCT MODELS 一致；ENF 为接触型问题启用自动稳定
        # （辊轴切点单节点接触 SDI 抖动会使 RP U2 无刚度奇异，VCCT 实测教训）。
        # ★ 本测试：stabilize 2e-4 → 1e-3（对齐参考模型 ENF-2022B 的 factor=0.001；
        #   参考模型 allsdtol=0 不设监控，本副本保留 allsdtol=0.05 监控比例，
        #   阻尼耗散能虚高会在提取侧暴露）。配合 ENF 回物理 K（interface_stiffness）。
        "static": {"dt0": 0.01, "t_total": 1.0, "dt_min": 1e-5, "dt_max": 0.05,
                   "inc": 1000,
                   "stabilize": 1e-3, "allsdtol": 0.05,
                   # ★ 裂缝段贴合闭合接触 SDI 抖动正则化（2026-11-25 探针实证）：
                   #   LC1-CFRP-ENF 裂缝段零间隙贴合（11-24 勘误口径），起步
                   #   接触节点开合翻转，SDI 60~108 次/迭代不收敛至 abort
                   #   （dt 剪到 1.5e-5 无效）；Step 内对裂缝接触对加自动接触
                   #   阻尼（stabilize=缩放系数 0.05）后完整收敛。
                   "stab_contact": 0.05},
        "mu": 0.1,
        "element": "CPE4R",
    },
}


def model_dir(model_name):
    if not CZM_ROOT:
        raise RuntimeError("CZM_ROOT 未配置：请在 run_czm_v3.py 顶部路径预设区配置并调 czm_v3_builder.configure()")
    return os.path.join(CZM_ROOT, model_name)


def make_model_config(model_name, **overrides):
    """深拷贝模型配置并应用覆盖项（x_bond/disp/output_every_n 等按工况微调）。

    overrides 值为 None 时忽略；以 "_" 开头的键直接写入（内部参数）。
    """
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

AD_T = _L_AD["t"]      # AD 胶厚度 mm（界面层厚，K = 模量/厚度；取自层定义，不重复写值）

# 每种模式的锁死参数与迭代参数（拟合流程 §4/§5：每阶段只动一个参数）
# ENF 的 Tn 不再是固定大值：必须由主控注入 DCB 收敛结果（见 locked_params）。
LOCKED = {"dcb": {"Ts": 1e3, "Tt": 1e3},     # DCB：Ts=Tt=1e3 锁死（剪切不损伤）
          "enf": {}}                         # ENF：Tn 由 DCB 收敛值注入（不锁死）


def locked_params(mode, tn=None):
    """该模式的锁死参数；ENF 的 Tn 必须由 DCB 收敛结果注入（缺失直接报错）。

    V3 顺序标定：先 DCB 定 Tn（剪向 Ts=Tt 锁死），再把收敛 Tn 代入 ENF 作
    法向强度（ENF 只迭代 Ts=Tt）。不再用 1e3 这种固定大值锁死 Tn——避免
    "法向永不损伤"的虚假假设掩盖法向强度/刚度对 ENF 响应的耦合。
    """
    d = dict(LOCKED[mode])
    if mode == "enf":
        if tn is None:
            raise ValueError("ENF 需要 DCB 收敛的 Tn（不再使用固定大值锁死）："
                             "请先完成 DCB 迭代，或用 tn 显式指定")
        d["Tn"] = float(tn)
    return d


def interface_stiffness(mode=None, t_ad=None):
    """Kn = scale·E_AD/t（固定不迭代）；Ks = Kt 按 KS_MODE 二选一（固定不迭代）。

    KS_MODE = "modulus_thickness"：Ks=Kt=scale·G_AD/t，G_AD=E/[2(1+ν)]
              （V2 原口径，按模量/厚度的物理剪切刚度）；
    KS_MODE = "equal_kn"         ：Ks=Kt=Kn=scale·E_AD/t（界面各向同刚）。
    scale 统一取 K_SCALE（=1.0，即 E/t 物理值；所有工况统一口径，
    不同工况用不同参数会破坏标定结果可比性）。
    mode/K_SCALE_ENF 仅保留兼容：K_SCALE_ENF 为 None 时不生效。
    t_ad：界面层厚 mm——★ 4b 新体系按案例从 specimen_config 界面层注入
    （LC1 0.0685 / LC2 0.2 / LC3 0.005），None 时回落旧定值 AD_T（0.015，
    仅旧链路 selftest/param_study 使用）。
    """
    ad = materials()["AD"]
    t = float(t_ad) if t_ad else AD_T
    scale = K_SCALE
    if mode is not None and K_SCALE_ENF is not None \
            and "enf" in str(mode).lower():
        scale = K_SCALE_ENF
    kn = scale * ad["E"] / t
    if KS_MODE == "equal_kn":
        ks = kn
    else:
        ks = scale * ad["E"] / (2.0 * (1.0 + ad["nu"])) / t
    return kn, ks


def model_name(token):
    """dcb/enf（或模型名）→ 几何基准模型名（MODELS 键）。"""
    alias = {"dcb": "D-Cu-DCB-Dry-CZM", "enf": "D-Cu-ENF-Dry-CZM"}
    name = alias.get(str(token).lower(), token)
    if name not in MODELS:
        raise SystemExit("未知模型 %r；可选 dcb | enf | all 或 %s"
                         % (token, " | ".join(sorted(MODELS.keys()))))
    return name


def czm_base(token):
    """CZM 基名（不带轮次后缀），如 dcb → D-Cu-DCB-Dry-CZM。"""
    return model_name(token)


def make_czm_config(token, rnd, Tn, Ts, Gc, disp=None, dx=None,
                    output_every=None, history_every=None, relax=None,
                    roller=None, t_ad=None):
    """构造某一轮次的 CZM 模型配置（几何深拷贝自基准模型 + CZM 界面参数）。

    output_every  ：场输出频率（每 n 个增量一帧，控制 ODB 体积）；
    history_every ：历史输出频率（P–δ 曲线取自此，默认 1 = 每个增量都记）；
    relax         ：内聚段末端放松固定长度 mm（对齐 VCCT 的 NTIED 固定长度放松；
                    由 run_czm_v3.py 的 RUN_RELAX_LEN 注入，缺失直接报错）；
    roller        ：ENF 三辊轴开关（True=VCCT 第六轮三辊轴口径，None 时取 True）；
    t_ad          ：界面层厚 mm（★ 4b 新体系按案例注入；None = 旧定值 AD_T）。
    """
    if relax is None:
        raise ValueError("缺少 relax（内聚段末端放松长度 mm）："
                         "请在 run_czm_v3.py 预设区配置 RUN_RELAX_LEN")
    cfg = make_model_config(model_name(token))
    kn, ks = interface_stiffness(mode=token, t_ad=t_ad)
    cfg["name"] = czm_base(token) + ("-%d" % rnd if rnd else "")
    cfg["bc"]["control"] = "disp"                # CZM 统一位移控制
    if disp is not None:
        cfg["bc"]["disp"] = disp
    cfg["_czm"] = {
        "Tn": float(Tn), "Ts": float(Ts), "Tt": float(Ts),
        "Gc": float(Gc), "Kn": kn, "Ks": ks, "Kt": ks,
        "stab": 1e-4,                            # Damage Stabilization（拟合流程 §4）
        "mu": cfg.get("mu", 0.1),
    }
    cfg["_relax_len"] = float(relax)
    cfg["_roller"] = bool(roller) if roller is not None else True
    if dx is not None:
        cfg["_dx_override"] = dx
    if output_every is not None:
        cfg["output_every_n"] = output_every
    if history_every is not None:
        cfg["history_every_n"] = history_every
    return cfg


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

def _elem_centroid_x(arm, eid):
    conn = arm["elements"][eid - 1]
    return sum(arm["nodes"][l - 1][0] for l in conn[:4]) / 4.0


def _split_iface(arm, x_coh, x_bond, bond_right=False):
    """界面单元按 x 分为三组：内聚段 / 放松段 / 裂缝段。

    bond_side=left（粘接段在左，现行约定）：内聚段 ≤x_coh / 放松段 x_coh~x_bond /
    裂缝段 >x_bond。bond_right=True（粘接段在右，标准 ENF）：内聚段 ≥x_coh /
    放松段 x_bond~x_coh / 裂缝段 <x_bond。

    放松段固定长度 = |x_bond - x_coh|（run_czm_v3.py 的 RUN_RELAX_LEN），语义对齐
    VCCT 的 NTIED 端部放松：该段不参与内聚（起裂前沿 = 内聚段裂缝侧末端），
    仅保留摩擦接触。relax=0 时退化为"内聚段 / 裂缝段"两组。
    """
    bond, mid, crack = [], [], []
    for eid in arm["iface_el_ids"]:
        xc = _elem_centroid_x(arm, eid)
        if bond_right:
            if xc >= x_coh - 1e-6:
                bond.append(eid)
            elif xc >= x_bond - 1e-6:
                mid.append(eid)
            else:
                crack.append(eid)
        else:
            if xc <= x_coh + 1e-6:
                bond.append(eid)
            elif xc <= x_bond + 1e-6:
                mid.append(eid)
            else:
                crack.append(eid)
    return sorted(bond), sorted(mid), sorted(crack)


def build_model(cfg):
    """构建 CZM_V3 模型，返回 (inp_text, meta)。"""
    czm = cfg["_czm"]
    # 内聚段末端放松固定长度（替代 VCCT 的 NTIED 放松节点；参数由 run_czm_v3.py
    # 的 RUN_RELAX_LEN 经 make_czm_config 注入 cfg["_relax_len"]，缺参直接报错）
    relax = cfg.get("_relax_len")
    if relax is None:
        raise ValueError("缺少 _relax_len（内聚段末端放松长度 mm）："
                         "请在 run_czm_v3.py 预设区配置 RUN_RELAX_LEN")
    relax = float(relax)
    x_bond = cfg["x_bond"]
    # ENF 粘接段朝向（_bond_side：left=粘接段在左 / right=在右，v2_cases 注入）
    bond_right = cfg.get("_bond_side", "left") == "right"
    if bond_right:
        if not (0.0 <= relax < cfg["L"] - x_bond):
            raise ValueError("RUN_RELAX_LEN=%g 无效：粘接段在右时须满足 "
                             "0 ≤ relax < L−x_bond=%g" % (relax, cfg["L"] - x_bond))
    elif not (0.0 <= relax < x_bond):
        raise ValueError("RUN_RELAX_LEN=%g 无效：须满足 0 ≤ relax < x_bond=%g" % (relax, x_bond))
    x_coh = x_bond + relax if bond_right else x_bond - relax   # 内聚段裂缝侧末端（起裂前沿）
    # ★ V2 网格优先级：_dx_override（V1 均匀对照）> _x_bands（分段表）> core/far 两档。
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
    is_enf = cfg["type"] == "ENF"
    etype = cfg["element"]
    st = cfg["static"]

    # ENF：辊轴开关（True=VCCT 第六轮三辊轴口径）；δ 测点恒为梁顶加载节点
    if not is_enf:
        rps = [("RP_UP", cfg["x_load"], H_up),
               ("RP_LOW", cfg.get("x_fix", cfg["x_load"]), -H_lo)]
        supL = supR = loadN = None
        roller = False
    else:
        rps = []
        supL = _outer_node_at(lo, cfg["x_support_L"])
        supR = _outer_node_at(lo, cfg["x_support_R"])
        loadN = _outer_node_at(up, cfg["x_load"])
        roller = bool(cfg.get("_roller", True))
    roller_r = float(ROLLER_COMMON["roller_r"])

    up_bond, up_relax, up_crack = _split_iface(up, x_coh, x_bond, bond_right)
    lo_bond, lo_relax, lo_crack = _split_iface(lo, x_coh, x_bond, bond_right)
    up_fri, lo_fri = up_relax + up_crack, lo_relax + lo_crack   # 摩擦接触主面（放松段+裂缝段）

    lines = []
    ap = lines.append

    ap("*Heading")
    ap("** Job name: %s  Model name: %s" % (cfg["name"], cfg["name"]))
    ap("** Generated by: czm_v3_builder.py (core/CZM_V4)")
    if bond_right:
        ap("** CZM: bond x=%g~%g cohesive(MAXS+ENERGY, stabilization=%g);"
           " relax x=%g~%g friction-only (relax_len=%g);"
           " crack x<%g frictional contact mu=%g"
           % (x_coh, cfg["L"], czm["stab"], x_bond, x_coh, relax,
              x_bond, czm["mu"]))
    else:
        ap("** CZM: bond x=0~%g cohesive(MAXS+ENERGY, stabilization=%g);"
           " relax x=%g~%g friction-only (relax_len=%g);"
           " crack x>%g frictional contact mu=%g"
           % (x_coh, czm["stab"], x_coh, x_bond, relax, x_bond, czm["mu"]))
    ap("** Loading: displacement control delta=%g mm; Kn/Ks/Kt=%g/%g/%g MPa/mm;"
       " Tn/Ts/Tt=%g/%g/%g MPa; Gc=%g N/mm"
       % (cfg["bc"]["disp"], czm["Kn"], czm["Ks"], czm["Kt"],
          czm["Tn"], czm["Ts"], czm["Tt"], czm["Gc"]))
    if is_enf:
        ap("** ENF: %s（以 VCCT 当前口径为准）"
           % ("three rigid rollers R=%g mm (R2D2)" % roller_r if roller
              else "3-point node loading, no roller"))
    ap("**")
    # ---------------- Parts ----------------
    parts = [("Part-1", up, True), ("Part-2", lo, False)]
    for pname, mesh, is_up in parts:
        bond, crack = (up_bond, up_fri) if is_up else (lo_bond, lo_fri)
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
        # 粘接段界面面（内聚接触 slave=上臂）与放松段+裂缝段界面面（摩擦接触）
        iface_face = "S1" if is_up else "S3"
        _emit_elset(ap, "_BOND_FACE", bond)
        ap("*Surface, type=ELEMENT, name=BOND_FACE")
        ap("_BOND_FACE, %s" % iface_face)
        _emit_elset(ap, "_CRACK_FACE", crack)
        ap("*Surface, type=ELEMENT, name=CRACK_FACE")
        ap("_CRACK_FACE, %s" % iface_face)
        if not is_up:
            # 下臂界面全长表面（FRI 接触对从面；对齐参考模型"摩擦对从面=下臂全长"写法，
            # 主面=上臂放松段+裂缝段——有效摩擦区仍由上臂决定）
            ap("*Surface, type=ELEMENT, name=IFACE_ALL")
            ap("_BOND_FACE, %s" % iface_face)
            ap("_CRACK_FACE, %s" % iface_face)
        # 最外侧面（DCB 耦合基础；ENF 辊轴接触的梁面 / 三点加载节点取自该面行）
        _emit_elset(ap, "_OUT_FACE", mesh["outer_el_ids"])
        ap("*Surface, type=ELEMENT, name=OUT_FACE")
        ap("_OUT_FACE, %s" % mesh["outer_face"])
        if cfg["type"] == "DCB":
            ap("*Elset, elset=_LOAD_SURF")
            _emit_chunk(ap, mesh["elsets"]["LOAD_ELS"])
            ap("*Surface, type=ELEMENT, name=%s" % ("LOAD_TOP" if is_up else "LOAD_BOT"))
            ap("_LOAD_SURF, %s" % mesh["outer_face"])
            x_fix = cfg.get("x_fix")
            if (not is_up and x_fix is not None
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

    # ENF 辊轴 Part（严格按 VCCT 当前口径 = 归档参考模型
    # 的 Part-3/4/5 写法）：R2D2 刚性单元离散整圆——157 节点/157 单元闭合成环、
    # 逆时针遍历、起始角与参考模型一致（-81.87°，节点 1 在 (0.7071, -4.9497)·R/5），
    # 半径按实际辊轴 roller_r 缩放。Part 内不含 Nset/Surface：RP 为装配层独立
    # 节点（位于辊轴中心），刚体面在装配层用 elset+*Surface(ELEMENT, SNEG) 定义。
    # （弃用解析刚体面方案：2D 解析面法向 = 行进方向顺时针 90°，方向极易弄反，
    # 反了则第 1 增量即报 40+ mm"严重过盈"发散——datacheck 查不出。）
    if roller:
        n_seg = int(ROLLER_COMMON["roller_seg"])
        th0 = math.atan2(-4.94974756 / 5.0, 0.707106769 / 5.0)   # 参考模型起始角
        for rname in ("ROLLER", "ROLLER_SUP_L", "ROLLER_SUP_R"):
            ap("** ---- 辊轴 %s（R2D2 刚性单元整圆，R=%g mm，%d 段）----"
               % (rname, roller_r, n_seg))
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
        # 刚体化：ref node + elset（同参考模型 *Rigid Body, ref node=..., elset=...）
        for ename, iname, rnset in (("EL_ROLLER", "ROLLER-1", "RP_LOAD"),
                                    ("EL_ROLLER_SL", "ROLLER_SUP_L-1", "RP_SUP_L"),
                                    ("EL_ROLLER_SR", "ROLLER_SUP_R-1", "RP_SUP_R")):
            ap("*Elset, elset=%s, instance=%s, generate" % (ename, iname))
            ap("%8d, %8d,      1" % (1, n_seg))
        ap("*Rigid Body, ref node=RP_LOAD, elset=EL_ROLLER")
        ap("*Rigid Body, ref node=RP_SUP_L, elset=EL_ROLLER_SL")
        ap("*Rigid Body, ref node=RP_SUP_R, elset=EL_ROLLER_SR")
        # 辊轴刚体接触面（element-based，SNEG=圆外侧，同参考模型 _PickedSurf45/47/49）
        for sname, iname in (("ROLLER_SURF", "ROLLER-1"),
                             ("ROLLER_SURF_SL", "ROLLER_SUP_L-1"),
                             ("ROLLER_SURF_SR", "ROLLER_SUP_R-1")):
            ap("*Elset, elset=_%s_ELS, internal, instance=%s, generate" % (sname, iname))
            ap("%8d, %8d,      1" % (1, n_seg))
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
        # DCB：RP + 分布耦合到端部加载区（单元面，CAE 可读；缺失时 RP 成孤立
        # 节点被删除 → 后续 *Boundary/*Node Output 报 set 未定义）；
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
        # ENF 测点集合（辊轴/无辊轴共用）：LOAD_NODES 为 δ 测点（梁顶加载节点）
        ap("** ENF: 3-point loading node sets")
        ap("*Nset, nset=LOAD_NODES, instance=Part-1-1")
        ap("%8d," % loadN)
        ap("*Nset, nset=SUPPORT_L_NODES, instance=Part-2-1")
        ap("%8d," % supL)
        ap("*Nset, nset=SUPPORT_R_NODES, instance=Part-2-1")
        ap("%8d," % supR)
    ap("*End Assembly")
    ap("**")

    # ---------------- 材料（唯一来源 = 材料卡，无兜底值）----------------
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

    # ---------------- 接触属性（内聚 + 摩擦 + 辊轴）----------------
    ap("** INTERACTION PROPERTIES")
    ap("** 粘接段：表面内聚（MAXS 起始 + ENERGY 演化 + 损伤稳定化）")
    ap("*Surface Interaction, name=INT_COH")
    ap("1.,")
    ap("*Surface Behavior, pressure-overclosure=HARD")
    ap("*Cohesive Behavior")
    ap(" %g, %g, %g" % (czm["Kn"], czm["Ks"], czm["Kt"]))
    ap("*Damage Initiation, criterion=MAXS")
    ap(" %g, %g, %g" % (czm["Tn"], czm["Ts"], czm["Tt"]))
    ap("*Damage Evolution, type=ENERGY")
    ap(" %g," % czm["Gc"])
    ap("*Damage Stabilization")
    ap(" %g" % czm["stab"])
    ap("**")
    ap("** 裂缝段：硬接触 + 摩擦（初始间隙 15 μm = AD 缺口）")
    ap("*Surface Interaction, name=INT_FRI")
    ap("1.,")
    ap("*Friction")
    ap(" %g," % czm["mu"])
    ap("*Surface Behavior, pressure-overclosure=HARD")
    ap("**")
    if roller:
        # 辊轴-板接触：按参考模型 IntProp-2（= VCCT INT_ROLLER 原样）：
        # μ=0.1 摩擦（slip tolerance=0.005）+ HARD 硬接触
        ap("** 辊轴-板接触（对齐 VCCT INT_ROLLER / 参考模型 IntProp-2）")
        ap("*Surface Interaction, name=INT_ROLLER")
        ap("1.,")
        ap("*Friction, slip tolerance=0.005")
        ap(" %g," % ROLLER_COMMON["mu_roller"])
        ap("*Surface Behavior, pressure-overclosure=HARD")
        ap("**")

    # ---------------- 永久边界条件 ----------------
    ap("** BOUNDARY CONDITIONS (permanent)")
    if not is_enf:
        ap("*Boundary")
        # 参照参考模型 VCCT_DCB.inp：下方耦合点全固定，仅上方耦合点加载
        ap("RP_LOW, 1, 1")
        ap("RP_LOW, 2, 2")
    elif roller:
        # 辊轴模式（对齐 VCCT 辊轴口径）：竖向支承经支撑辊轴接触传递 → 支撑辊轴
        # RP 全固定；梁的刚体水平平移由左支点梁节点 U1 约束消除（等效真实装置的
        # "固定铰支+滚动辊轴"；辊轴 μ=0.1 摩擦亦提供部分切向约束）。
        # 加载辊轴 RP：水平定位 + 转动约束（摩擦切向力小，扭矩可忽略），U2 留给加载。
        ap("*Boundary")
        ap("RP_SUP_L, 1, 2")
        ap("RP_SUP_L, 6, 6")
        ap("RP_SUP_R, 1, 2")
        ap("RP_SUP_R, 6, 6")
        ap("SUPPORT_L_NODES, 1, 1")
        ap("RP_LOAD, 1, 1")
        ap("RP_LOAD, 6, 6")
    else:
        ap("*Boundary")
        # 三点加载（参照参考模型 Set-4/Set-5）：左支点全固定（水平定位+竖向支承），
        # 右支点简支（仅竖向）；上臂水平自由度经粘接段内聚接触传递至下臂
        ap("SUPPORT_L_NODES, 1, 2")
        ap("SUPPORT_R_NODES, 2, 2")
    ap("**")

    # ---------------- 接触对 ----------------
    ap("** INTERACTIONS")
    ap("*Contact Pair, interaction=INT_COH, small sliding, type=SURFACE TO SURFACE")
    ap("Part-1-1.BOND_FACE, Part-2-1.BOND_FACE")
    ap("*Contact Pair, interaction=INT_FRI, small sliding, type=SURFACE TO SURFACE")
    # 对齐参考模型 INTZPROP-1：从面=下臂全长界面（s_Surf-5），主面=上臂放松段+裂缝段（m_Surf-5）
    ap("Part-2-1.IFACE_ALL, Part-1-1.CRACK_FACE")
    if roller:
        # 辊轴接触对：按 VCCT 辊轴口径（参考模型 Int-3~5）type=SURFACE TO SURFACE，
        # slave=梁面（变形体）在前、master=辊轴刚体面（R2D2 单元面 SNEG）在后；
        # 有限滑动（无 small sliding）。adjust 合上 R2D2 弦差初始间隙
        # ≈ R(1-cos(pi/157)) ≈ 0.4 μm，使接触从第 1 迭代即闭合（否则 RP U2
        # 无刚度奇异，解冻结为 0，VCCT 实测教训）。
        ap("** load roller contact")
        ap("*Contact Pair, interaction=INT_ROLLER, type=SURFACE TO SURFACE, adjust=%g"
           % ROLLER_COMMON["adjust"])
        ap("Part-1-1.OUT_FACE, ROLLER_SURF")
        ap("** support roller contacts")
        ap("*Contact Pair, interaction=INT_ROLLER, type=SURFACE TO SURFACE, adjust=%g"
           % ROLLER_COMMON["adjust"])
        ap("Part-2-1.OUT_FACE, ROLLER_SURF_SL")
        ap("*Contact Pair, interaction=INT_ROLLER, type=SURFACE TO SURFACE, adjust=%g"
           % ROLLER_COMMON["adjust"])
        ap("Part-2-1.OUT_FACE, ROLLER_SURF_SR")
    ap("** ----------------------------------------------------------------")

    def _peak_watch_spec():
        """peak watch 监控集合（P/δ 口径与 czm_v3_extract_odb 完全一致）。

        ★ 2026-11-25 口径：力/位移提取点 = 加载点（位移控）——
        P = 加载点反力 |RF2|（DCB=RP_UP；ENF 辊轴=RP_LOAD、无辊轴=LOAD_NODES），
        δ = 加载点位移（DCB=RP_UP；ENF=LOAD_NODES）。
        sets = 全部 *NODE PRINT 输出集合（支点/固定端反力仍打印作诊断）；
        p = P 口径（各集合 |RF2| 求和）；d = δ 口径（diff=两集合 U2 之差 /
        abs=单集合 |U2|）。
        """
        if not is_enf:
            return {"sets": ["RP_UP", "RP_LOW"], "p": ["RP_UP"],
                    "d": {"mode": "abs", "sets": ["RP_UP"]}}
        if roller:
            return {"sets": ["LOAD_NODES", "RP_LOAD", "RP_SUP_L", "RP_SUP_R"],
                    "p": ["RP_LOAD"],
                    "d": {"mode": "abs", "sets": ["LOAD_NODES"]}}
        return {"sets": ["LOAD_NODES", "SUPPORT_L_NODES", "SUPPORT_R_NODES"],
                "p": ["LOAD_NODES"],
                "d": {"mode": "abs", "sets": ["LOAD_NODES"]}}

    def _output_requests():
        ap("**")
        ap("** OUTPUT REQUESTS (场输出按 output_every 稀疏，历史输出按 history_every 每增量)")
        freq = cfg.get("output_every_n")            # 场输出：每 freq 个增量一帧
        hfreq = cfg.get("history_every_n", 1)       # 历史输出：每 hfreq 个增量（1=全记）
        if freq:
            ap("*Output, field, frequency=%d" % int(freq))
        else:
            ap("*Output, field, time interval=%g" % cfg.get("field_int", 0.1))
        ap("*Node Output")
        ap("RF, U")
        for pname in ("Part-1", "Part-2"):
            # STATUS 参照参考模型 ① 放 *Element Output（*Contact Output 下报
            # "OUTPUT REQUEST STATUS IS NOT AVAILABLE FOR THIS OPTION"）
            ap("*Element Output, directions=YES, elset=%s-1.SOLID_ELS" % pname)
            ap("S, E, STATUS")
        ap("*Contact Output")
        ap("CDISP, CSTRESS, CSDMG, CSMAXSCRT, CSQUADSCRT")
        ap("**")
        # 历史输出（P–δ 曲线的数据源）默认每个增量都记，不随场输出稀疏化：
        # 拟合用的是 P_peak 与峰前形状，历史加密才能保证峰值不被"跳采样"漏掉。
        if freq:
            ap("*Output, history, variable=PRESELECT, frequency=%d" % int(hfreq))
            ap("*Output, history, frequency=%d" % int(hfreq))
            ap("*Energy Output")
            ap("ALLVD, ALLIE, ALLSD")
            hist_freq = "*Output, history, frequency=%d" % int(hfreq)
        else:
            ap("*Output, history, variable=PRESELECT, time interval=%g"
               % cfg.get("field_int", 0.1))
            ap("*Output, history, time interval=%g" % cfg.get("hist_int", 0.05))
            ap("*Energy Output")
            ap("ALLVD, ALLIE, ALLSD")
            hist_freq = "*Output, history, time interval=%g" % cfg.get("hist_int", 0.05)
        # 每个节点集单独一个 history 块（同一块内混用 Energy/Node 输出会报
        # "OUTPUT REQUEST STATUS IS NOT AVAILABLE FOR THIS OPTION"）
        if not is_enf:
            for nm, _x, _y in rps:
                ap(hist_freq)
                ap("*Node Output, nset=%s" % nm)
                ap("U2, RF2")
        elif roller:
            # 辊轴模式：δ 取梁顶加载节点 U2（不变）；P 由支撑辊轴 RP 反力测得
            # （梁支点竖向支承经接触传递，节点 RF2 不再含支反力）
            ap(hist_freq)
            ap("*Node Output, nset=LOAD_NODES")
            ap("U2, RF2")
            for nm in ("RP_LOAD", "RP_SUP_L", "RP_SUP_R"):
                ap(hist_freq)
                ap("*Node Output, nset=%s" % nm)
                ap("U2, RF2")
        else:
            for setname in ("LOAD_NODES", "SUPPORT_L_NODES", "SUPPORT_R_NODES"):
                ap(hist_freq)
                ap("*Node Output, nset=%s" % setname)
                ap("U2, RF2")
        # ★ peak watch（越峰即杀）：*NODE PRINT 每增量落 .dat，
        #   czm_peak_watch 轮询解析；集合与提取器 P/δ 口径一致（见 spec）。
        #   仅 CZM 侧（VCCT 不加）；.dat 增量约几行，体积可忽略。
        ap("**")
        ap("** NODE PRINT (peak watch: .dat 实时载荷监测，每增量)")
        for nm in _peak_watch_spec()["sets"]:
            ap("*Node Print, nset=%s, frequency=1" % nm)
            ap("U2, RF2")

    def _apply_disp(frac):
        """位移控制加载（载荷比 = 位移比）：DCB 上方 RP 张开 / ENF 下压。"""
        ap("*Boundary")
        if not is_enf:
            ap("RP_UP, 2, 2, %g" % (cfg["bc"]["disp"] * frac))
        elif roller:
            # ENF 位移控制（辊轴）：加载辊轴 RP 下压（负向 U2）
            ap("RP_LOAD, 2, 2, %g" % (-cfg["bc"]["disp"] * frac))
        else:
            # ENF 位移控制（无辊轴）：加载节点直接下压（负向 U2）
            ap("LOAD_NODES, 2, 2, %g" % (-cfg["bc"]["disp"] * frac))

    # —— 单步加载（对齐 VCCT 当前口径：单步 *Static）——
    # DCB：无辊轴接触，不启用自动稳定；ENF：接触型问题（辊轴切点单节点接触 +
    # 裂面接触），启用 *Static, stabilize（VCCT MODELS 保留值 2e-4/0.05）。
    ap("** STEP: Step-1 (单步全量位移，位移控制)")
    ap("*Step, name=Step-1, nlgeom=YES, inc=%d" % st["inc"])
    if is_enf:
        ap("*Static, stabilize=%g, allsdtol=%g"
           % (st.get("stabilize", 2e-4), st.get("allsdtol", 0.05)))
        # ★ 裂缝段贴合闭合接触的 SDI 抖动正则化（LC1-CFRP-ENF 12 轮全 abort
        #   的根因，见 static.stab_contact 注释；DCB 裂面有间隙不启用）
        ap("*Contact Controls, slave=Part-2-1.IFACE_ALL, stabilize=%g"
           % st.get("stab_contact", 0.05))
    else:
        ap("*Static")
    ap("%g, %g, %g, %g" % (st["dt0"], st["t_total"], st["dt_min"], st["dt_max"]))
    ap("** LOADS (displacement control)")
    _apply_disp(1.0)
    _output_requests()
    ap("*End Step")

    meta = {
        "name": cfg["name"], "type": cfg["type"],
        "L": cfg["L"], "x_bond": x_bond,
        "bond_side": cfg.get("_bond_side", "left"),   # ENF 粘接段朝向
        "relax_len": relax, "x_coh_end": x_coh,   # 内聚段末端放松（对齐 VCCT 起裂前沿）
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
        "H_upper": H_up, "H_lower": H_lo,
        "crack_gap_mm": max(float(r.get("y0", 0.0)) for r in cfg["upper"]["regions"]),
        "row_dy_upper_mm": sorted(set(round(up["levels"][k + 1] - up["levels"][k], 9)
                                      for k in range(len(up["levels"]) - 1))),
        "row_dy_lower_mm": sorted(set(round(lo["levels"][k + 1] - lo["levels"][k], 9)
                                      for k in range(len(lo["levels"]) - 1))),
        "control": "disp", "disp": cfg["bc"]["disp"],
        "mu": czm["mu"],
        "roller": roller,
        "roller_r": roller_r if roller else None,
        "hard_cols": [cols[i] for i in hard_idx],
        "materials": used,
        "rps": dict((nm, [x, y]) for nm, x, y in rps),
        # ENF 历史输出集合（提取脚本按 name 匹配 ODB historyRegion）：
        # 辊轴模式 P 取 RP_SUP_L/RP_SUP_R 反力；无辊轴模式取支点节点反力。
        "history_sets": ({"LOAD": ("Part-1-1", loadN),
                          "SUP_L": ("RP_SUP_L" if roller else "Part-2-1", 2 if roller else supL),
                          "SUP_R": ("RP_SUP_R" if roller else "Part-2-1", 3 if roller else supR)}
                         if is_enf else {}),
        "history_setnames": ({"LOAD": "LOAD_NODES",
                              "SUP_L": "RP_SUP_L" if roller else "SUPPORT_L_NODES",
                              "SUP_R": "RP_SUP_R" if roller else "SUPPORT_R_NODES"}
                             if is_enf else {}),
        "rp_labels": (dict((nm, RP_ID0 + k) for k, (nm, _x, _y) in enumerate(rps))
                      if not is_enf else {}),
        # peak watch 监控集合（czm_peak_watch 按 NODE SET 名归位，P/δ 口径
        # 与 czm_v3_extract_odb 一致；旧 meta 无此键 → 监控静默跳过）
        "peak_watch": _peak_watch_spec(),
        "rollers": ([{"name": "ROLLER-1", "role": "load", "x": cfg["x_load"],
                      "y": H_up + roller_r, "r": roller_r}] +
                    [{"name": rn + "-1", "role": "support",
                      "x": sx, "y": -H_lo - roller_r, "r": roller_r}
                     for rn, sx in (("ROLLER_SUP_L", cfg["x_support_L"]),
                                    ("ROLLER_SUP_R", cfg["x_support_R"]))] if roller else []),
        "czm": dict(czm),
        "n_bond_els_up": len(up_bond), "n_relax_els_up": len(up_relax),
        "n_crack_els_up": len(up_crack),
    }
    return "\n".join(lines) + "\n", meta


