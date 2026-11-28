# -*- coding: utf-8 -*-
r"""V2 统一评价器（A03/A04）：唯一收敛/有效性判定实现。

设计要点（各阶段与总报告重规划方案 §4.4、Codex 检查 A03/A04/A06/A08）：
  · 纯函数、无求解/无写文件副作用；调用方传入轮次记录与当前配置；
  · 新算返回、重启读取（read_converged）、逐轮 CSV、V2_summary、组参数表、
    迭代统计共用本模块 → 同一轮在所有视图判定一致；
  · 缺失/非有限/非正数值明确拒绝（不把缺位移当成功、不把 0 冒充观测）；
  · 拟合判定与物理质量分开输出：acceptance（接受口径）+ reasons（拒绝原因码）
    + quality（护栏/网格/依赖一致性标注）；
  · 宽判（未完算但越峰且偏差达标）保留独立标签 accepted_wide 与中止原因；
  · ENF 能量平衡核验（v3）：E_bal=ALLDMD/(Gc×(x_bond−CSDMG_x))，0.6~1.5
    之外拒绝（疑似伪峰/伪响应），缺字段待核验，不误伤历史交付轮；
  · policy_version 随判定输出，tol 变化不会与历史结果混淆。
"""

import math

POLICY_VERSION = "unified-eval-3"   # v3：ENF 增加能量平衡 E_bal 核验（防误杀伪峰）
CROSS_RTOL = 0.01              # 越峰判据：|δ_peak-δ_final|/|δ_final| > 1%
DEFAULT_TOL = 0.05
EBAL_MIN = 0.6                 # ENF 能量平衡下限：ALLDMD/(Gc×(x_bond−CSDMG_x))
EBAL_MAX = 1.5                 # ENF 能量平衡上限（挡"裂纹未扩展而损伤已铺开"）
X_TIP0 = 70.0                  # 名义裂尖（meta.x_bond 缺失时兜底）

# acceptance 取值
ACC_ACCEPTED = "accepted"           # 常规接受（完成 + 越峰 + 达标 + 无拒绝）
ACC_WIDE = "accepted_wide"          # 宽判接受（未完算但越峰 + 达标 + 无拒绝）
ACC_CANDIDATE = "candidate"         # 候选值（P/T 有效但未达容差/未越峰/待核验，不作交付）
ACC_REJECTED = "rejected"           # 被护栏/依赖/网格一致性拒绝
ACC_V1_REF = "v1_reference"         # V1 历史：仅供初值/外推参考（C02：≠ 当前模型正式接受）

# reasons 原因码
R_MISSING_P = "missing_P"
R_MISSING_T = "missing_T"
R_NONFINITE = "nonfinite"
R_NOT_CROSSED = "not_crossed"
R_DEV_OVER_TOL = "dev_over_tol"
R_TN_MISMATCH = "tn_mismatch"
R_TN_MISSING = "tn_missing"         # ENF 轮次 meta 缺 Tn / Tn 非有限（C02）
R_TN_UNVERIFIED = "tn_unverified"   # 无正式 DCB 接受值可核对（依赖缺失，C02）
R_CAP_REJECT = "cap_reject"
R_MESH_MISMATCH = "mesh_mismatch"
R_MESH_PENDING = "mesh_unverified"  # 网格信息缺失 → 待核验（不得正式接受，C02）
R_V1_LEGACY = "v1_legacy"
R_WIDE = "wide_sta_not_completed"
R_INVALID_TARGET = "invalid_target"  # target/tol 入口校验失败（C02）
R_INVALID_TOL = "invalid_tol"
R_EBAL_REJECT = "ebal_reject"   # ENF 能量平衡越界（疑似伪峰/伪响应）
R_EBAL_PENDING = "ebal_pending"  # ENF 能量平衡字段缺失（旧轮次/探针，待核验）

# ★ Gc 能量自洽反演策略（2026-11-25 定案，v2_czm.RUN_GC_INV 注入；同进程内
#   v2_czm / v2_report / v2_round_stats 共享本模块实例，报表/统计层一并生效）：
#   Gc 是迭代变量（试验峰值为准绳按 P∝√Gc 反演），"轮次 Gc ≠ VCCT Gc"
#   不再构成 gc_stale 拒绝理由——expected_gc 校验整体停用。
GC_INV = False


def is_num(v):
    """有限实数（bool 排除）；缺失/NaN/inf → False。"""
    return isinstance(v, (int, float)) and not isinstance(v, bool) \
        and math.isfinite(float(v))


def crossed_peak(summ, rtol=CROSS_RTOL):
    """P–δ 是否已越过单调峰值（δ_peak 与 δ_final 明显分离）。"""
    dp = (summ or {}).get("delta_peak")
    df = (summ or {}).get("delta_final")
    if not is_num(dp) or not is_num(df):
        return False
    return abs(dp - df) > rtol * max(abs(df), 1e-6)


def energy_balance(summ, cz, meta):
    """ENF 能量平衡 E_bal = ALLDMD/(Gc×净开裂面积)；缺字段返回 None。

    ≈1 表示内聚耗散与输入 Gc×净开裂面积相符；明显偏低（<0.6）指向
    损伤带钉住的伪峰/伪响应，明显偏高（>1.5）指向裂纹未真正扩展而
    损伤已铺开。字段均来自 *_extract_summary.json / meta.json，只读计算。
    净开裂面积方向随粘接段朝向（meta.bond_side，2026-11-24 补）：裂缝自
    x_bond 向粘接段内扩展——bond_side=left 净面积 = x_bond−CSDMG_x，
    right（标准 ENF）= CSDMG_x−x_bond；旧 meta 无该字段按 left（向后兼容）。
    """
    dmd, gc = (summ or {}).get("ALLDMD"), (cz or {}).get("Gc")
    front = (summ or {}).get("CSDMG_x")
    xtip = (meta or {}).get("x_bond")
    if not is_num(xtip):
        xtip = X_TIP0
    if not (is_num(dmd) and is_num(gc) and is_num(front) and is_num(xtip)):
        return None
    if (meta or {}).get("bond_side") == "right":
        da = float(front) - float(xtip)
    else:
        da = float(xtip) - float(front)
    if float(gc) <= 0 or da <= 0:
        return None
    return float(dmd) / (float(gc) * da)


GUARD_SCALE = 1.0               # ENF 伪响应护栏整体缩放（run_v2 注入；1.0=原策略）


def cap_allow(lefm_cap, target):
    """ENF 伪响应护栏允许上限（策略 v1）：GUARD_SCALE×max(1.02×VCCT 稳态峰值, 1.05×实测目标 P)。

    注意（A08）：1.05×target 与默认 5% 拟合容差绑定，tol 变更时须复核；
    本函数只提供上限，"拟合达标"与"物理质量"在 evaluate_czm_round 分开输出。
    GUARD_SCALE 由主控 RUN_GUARD_SCALE 注入（>1 时放宽护栏，
    允许超 LEFM 平台的轮次进入历史——属"先跑通、后分析"的临时口径）。
    """
    if not is_num(lefm_cap) or not is_num(target) or target <= 0:
        return None
    return float(GUARD_SCALE) * max(1.02 * float(lefm_cap), 1.05 * float(target))


def bands_equal(a, b):
    """分段表一致性（None==None 视为一致，覆盖均匀 dx 对照口径）。"""
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    try:
        return [[float(x) for x in row] for row in a] \
            == [[float(x) for x in row] for row in b]
    except (TypeError, ValueError):
        return False


def evaluate_czm_round(r, mode, target, tol=DEFAULT_TOL, tn_ref=None,
                       lefm_cap=None, cur_bands=None, expected_gc=None):
    """评价单个 CZM 轮次记录（scan_rounds / report 扫描的统一元素格式）。

    r 至少含：rnd、sta、meta（含 czm{...}）、summary、v1（可选）。
    返回 dict（本函数不抛异常，缺字段→status=invalid+reason）：
      rnd/sta/T/P/dev/crossed/acceptance/converged/reasons/mesh_ok
    mesh_ok：True/False（可比较时）；None=旧结果缺 x_bands → 待核验。
    C02 收紧：
      · mesh_ok 非 True（不一致/待核验）一律不得 accepted/converged；
      · ENF 依赖：轮次缺/非有限 Tn → 拒绝；无正式 DCB 值可核对（tn_ref 缺失）
        → 待核验（不得正式接受）；
      · V1 轮次 → acceptance=v1_reference（仅供初值/外推，非当前模型正式结果）；
      · target/tol 有限性入口校验，非法 → rejected。
    """
    out = {"rnd": (r or {}).get("rnd"), "sta": (r or {}).get("sta"),
           "T": None, "P": None, "dev": None, "crossed": False,
           "energy_balance": None,
           "acceptance": ACC_REJECTED, "converged": False,
           "reasons": [], "mesh_ok": None, "policy_version": POLICY_VERSION}
    meta = (r or {}).get("meta") or {}
    summ = (r or {}).get("summary") or {}
    cz = meta.get("czm") or {}
    t = cz.get("Tn" if mode == "dcb" else "Ts")
    p = summ.get("P_peak")
    is_v1 = bool((r or {}).get("v1"))
    if GC_INV:
        expected_gc = None                 # Gc 反演策略：停用 stale 校验

    # —— 入口校验（C02）：target/tol 必须有限且为正（调用方 bug 显式暴露）
    if not is_num(target) or float(target) <= 0:
        out["reasons"].append(R_INVALID_TARGET)
        return out
    if not is_num(tol) or not (0.0 < float(tol) <= 1.0):
        out["reasons"].append(R_INVALID_TOL)
        return out
    target, tol = float(target), float(tol)

    # —— 网格一致性（A04）：V2 分段表比对；旧结果缺表 → 待核验
    if is_v1:
        out["reasons"].append(R_V1_LEGACY)
        out["mesh_ok"] = None
    else:
        rb = meta.get("x_bands")
        if rb is None and cur_bands is None:
            out["mesh_ok"] = True
        elif rb is None or cur_bands is None:
            out["mesh_ok"] = None                 # 单边缺信息 → 待核验，不算错配
            out["reasons"].append(R_MESH_PENDING)
        else:
            out["mesh_ok"] = bands_equal(rb, cur_bands)
            if not out["mesh_ok"]:
                out["reasons"].append(R_MESH_MISMATCH)

    # —— 数值有效性：P/T 缺失或非有限直接拒绝（不把缺位移当成功）
    if not is_num(p) or float(p) <= 0:
        out["reasons"].append(R_MISSING_P if p is None else R_NONFINITE)
        return out
    if not is_num(t) or float(t) <= 0:
        out["reasons"].append(R_MISSING_T if t is None else R_NONFINITE)
        return out
    p, t = float(p), float(t)
    out["P"], out["T"] = p, t
    out["crossed"] = crossed_peak(summ)

    # —— ENF 依赖与护栏（A04/A08/C02）
    tn_missing = tn_unverified = ebal_bad = ebal_pending = False
    if mode == "enf":
        tn_used = cz.get("Tn")
        if not is_num(tn_used):
            # 轮次自身缺 Tn / 非有限 → 依赖不可核，拒绝
            out["reasons"].append(R_TN_MISSING)
            tn_missing = True
        elif not is_num(tn_ref) or tn_ref <= 0 or tn_used <= 0:
            out["reasons"].append(R_TN_UNVERIFIED)
            tn_unverified = True
        elif tn_ref is not None and is_num(tn_ref) \
                and abs(float(tn_used) - float(tn_ref)) > 1e-6 * max(1.0, abs(tn_ref)):
            out["reasons"].append(R_TN_MISMATCH)
        elif tn_ref is None:
            # 无正式 DCB 接受值可核对 → 待核验（不得正式接受）
            out["reasons"].append(R_TN_UNVERIFIED)
            tn_unverified = True
        cap = cap_allow(lefm_cap, target)
        if cap is not None and p > cap:
            out["reasons"].append(R_CAP_REJECT)
        # 能量平衡防伪峰：真峰 E_bal≈1；低值指向损伤带钉住
        ebal = energy_balance(summ, cz, meta)
        out["energy_balance"] = ebal
        if out["crossed"]:
            # ★ EBAL 拒绝仅对越峰轮次生效（防伪峰 = 越峰后损伤带钉住的假峰）。
            #   未越峰轮次 E_bal 偏低是"强度不足、损伤铺开未起裂扩展"的预期
            #   中间态，应由迭代器调强分支（×6 上调）推进；此前未区分，未越峰
            #   轮被 ebal_reject 提前拒绝 → 不入历史 → 续算回初值 → 同参数
            #   死循环（20261124 实跑 3×ENF R1→R2 完全复现）。
            if ebal is None:
                out["reasons"].append(R_EBAL_PENDING)
                ebal_pending = True
            elif not (EBAL_MIN <= ebal <= EBAL_MAX):
                out["reasons"].append(R_EBAL_REJECT)
                ebal_bad = True

    # —— 拟合判定
    dev = abs(p - target) / target
    out["dev"] = dev
    if not out["crossed"]:
        out["reasons"].append(R_NOT_CROSSED)
    if dev > tol:
        out["reasons"].append(R_DEV_OVER_TOL)

    fit_ok = out["crossed"] and dev <= tol
    gc_bad = False
    if expected_gc is not None:
        used = cz.get("Gc")
        gc_bad = (not is_num(expected_gc) or expected_gc <= 0
                  or not is_num(used) or used <= 0
                  or abs(used - expected_gc) > 1e-6 * max(1., abs(expected_gc)))
        if gc_bad:
            out["reasons"].append("gc_stale_or_missing")
    blocked = tn_missing or (R_TN_MISMATCH in out["reasons"]) \
        or (R_CAP_REJECT in out["reasons"]) \
        or (R_MESH_MISMATCH in out["reasons"]) or gc_bad or ebal_bad
    pending = (not is_v1 and out["mesh_ok"] is not True) or tn_unverified \
        or ebal_pending
    if blocked:
        out["acceptance"] = ACC_REJECTED
    elif is_v1:
        # V1 历史：仅供初值/外推参考，永不作为当前模型正式接受（C02）
        out["acceptance"] = ACC_V1_REF if fit_ok else ACC_CANDIDATE
    elif not fit_ok:
        # P/T 有效但未达容差/未越峰 → 候选值（不作正式交付）
        out["acceptance"] = ACC_CANDIDATE
    elif pending:
        # 拟合达标但网格/依赖待核验 → 不正式接受（C02）
        out["acceptance"] = ACC_CANDIDATE
    else:
        out["converged"] = True
        if out["sta"] == "completed":
            out["acceptance"] = ACC_ACCEPTED
        else:
            out["acceptance"] = ACC_WIDE
            out["reasons"].append(R_WIDE)
    return out


def select_result(evals):
    """从评价列表选正式结果（保持"较后有效轮"意图：接受轮中取最大轮号）。

    evals 每项为 evaluate_czm_round 输出；只接受 accepted / accepted_wide
    （C02：candidate / v1_reference / rejected 一律不入正式交付）。
    返回选中项或 None。探针与被拒绝轮次不可能入选。
    """
    cands = [e for e in evals
             if e.get("acceptance") in (ACC_ACCEPTED, ACC_WIDE)]
    if not cands:
        return None
    return sorted(cands, key=lambda e: e["rnd"])[-1]


def evaluate_vcct(vs):
    """VCCT 摘要有效性（A06）：Gc 有限正数 + 满载明确 True。

    返回 (valid, reasons)；缺满载字段 → "待核验"（不通过），旧口径当 True 已废弃。
    """
    reasons = []
    g = (vs or {}).get("Gc") if vs else None
    if not is_num(g):
        reasons.append("missing_Gc" if g is None else "nonfinite_Gc")
    elif float(g) <= 0:
        reasons.append("nonpositive_Gc")
    rl = (vs or {}).get("reached_full_load")
    if rl is not True:
        reasons.append("missing_full_load" if rl is None else "not_full_load")
    return (not reasons), reasons


# ---------------------------------------------------------------------------
# IO 助手：P–δ 曲线口径唯一来源（斜率回归与报告图表共用，B03 同口径）
# ---------------------------------------------------------------------------
def history_curve(path, mode):
    """读取 history CSV → [(δ_mm, P_Nmm)]（缺失列/全无效 → None）。

    与 evaluate_czm_round / _slope_from_history 完全同口径。
    ★ 2026-11-25 起力/位移提取点 = 加载点（位移控 history）：
      ENF δ=|U2_LOAD|，P=|RF2_LOAD|（加载点反力；旧口径 P=两支点反力之和，
      稳定化阻尼耗能会造成加载点/支点口径缺口）；DCB δ=|U2_RP_UP|（加载点
      RP_UP，RP_LOW 全固定、旧差值口径与之等价），P=|RF2_RP_UP|（不变）。
    缺失/非有限值行跳过（不补 0 冒充观测）。
    """
    import csv as _csv
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
            rows = list(_csv.DictReader(f))
    except OSError:
        return None
    if not rows:
        return None
    cols = rows[0].keys()
    need = ("U2_RP_UP", "RF2_RP_UP") if mode == "dcb" else ("U2_LOAD", "RF2_LOAD")
    if any(c not in cols for c in need):
        return None
    pts = []
    for r in rows:
        try:
            if mode == "dcb":
                u = abs(float(r.get("U2_RP_UP")))       # 加载点 RP_UP 位移
                p = abs(float(r.get("RF2_RP_UP")))      # 加载点反力
            else:
                u = abs(float(r.get("U2_LOAD")))        # 加载节点位移
                p = abs(float(r.get("RF2_LOAD")))       # 加载点反力
        except (TypeError, ValueError):
            continue
        if math.isfinite(u) and math.isfinite(p):
            pts.append((u, p))
    return pts or None
