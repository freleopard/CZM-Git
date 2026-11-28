# -*- coding: utf-8 -*-
r"""V2 整合版 · CZM 层：按工况迭代标定（DCB 迭 Tn / ENF 迭 Ts=Tt，并行）。

复用 CZM 构建器/运行器（czm_v3_builder / czm_v3_run，源码已整体复制到本目录
CZM_V4\ 子目录，经 sys.path 引入，自包含）。迭代口径沿用 CZM_V4
（现行口径）：

  · DCB：固定 Ts=Tt=1e3（LOCKED），只迭代 Tn（初值 RUN_TN_INIT）；
  · ENF：Tn 回填同组（同 胶/界面/湿度）DCB 工况的收敛 Tn，只迭代 Ts=Tt
    （初值 RUN_TS_INIT，割线外推安全上限 RUN_TS_CAP）；
  · Gc：取自同工况 VCCT 摘要（DCB→GcI / ENF→GcII；run\<VCCT-*>_extract_summary.json）；
  · 目标 P = 该工况三试件峰值均值，收敛判据偏差 ≤ RUN_TOL；
  · 加载位移 δ = 该工况三试件"载荷峰值处位移"均值 × 系数（DCB 1.05 / ENF
    1.00，口径：只算到峰值附近，不算扩展长尾段；缺失时用
    RUN_DISP_DCB / RUN_DISP_ENF 兜底；曲线未越峰时自动 ×RUN_DISP_ESCALATE
    放大，上限 RUN_DISP_ESCALATE_CAP，最多 2 次，不消耗轮次；未越峰但 P 已
    超目标 1.10 倍（有损伤）→ 不扩窗，按下界点计入割线）；
  · 界面刚度：统一 E_AD/t、G_AD/t 物理值（scale=1.0，不分工况缩放）；
  · 参数更新：首轮经验灵敏度，第二轮起相邻两轮 log-log 割线，更新限幅 [0.5, 2]
    （|dev|≤10% 时上步限幅 ×1.3，防平坦段大步跳进伪响应区；
    上一轮同参数未入历史时 ×0.8 下探防死循环）；
  · ENF 伪响应护栏：P 超过 1.02×同工况 VCCT 峰值（LEFM 稳态上限）的轮次不计入历史。

并发（v2_sched）：
  · 构建 INP / 换材料卡在 gen_lock 临界区内串行（builder 为模块级单例）；
  · 求解+提取在 job_slot 内执行，与 VCCT 共用作业槽池 → VCCT/CZM 并行不空转；
  · 阶段内按工况并行；ENF 阶段在两阶段模式下列在 DCB 阶段之后（Tn 依赖）。

目录契约：<OUT_ROOT>\CZM\CZM-<spec>-R<n>\{inp, meta.json, run\...}；
跳过/续算：扫描已有 -R<n> 轮次文件夹，最后轮已收敛 → 跳过（流水线规则 7）。

不收敛兜底（流水线规则 8）：求解未完成（aborted）时强制尝试提取；若 P–δ 已越过
单调峰值（delta_peak ≠ delta_final）则该轮计入历史继续迭代；否则记失败跳出
（流水线规则 10，failed.csv）。
"""

import csv
import json
import math
import os
import re
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

import v2_cases
import v2_report_store as _STORE
import v2_result_eval as _EV
import v2_sched

# 由 configure() 注入（未注入即报错，无兜底路径）
_CB = None                 # czm_v3_builder 模块
_CR = None                 # czm_v3_run 模块
_PW_ENABLED = False         # peak watch（越峰即杀）：configure 注入（run_some.RUN_PEAK_WATCH）
_OUT_ROOT = None           # <OUT_ROOT>\CZM
_DX = None
_RELAX_LEN = None
_OUTPUT_EVERY = None
_HISTORY_EVERY = 1
_K_SCALE = 1.0               # 统一 E/t 物理值（不再分 DCB/ENF 缩放）
_K_SCALE_ENF = 1.0           # 保留兼容注入；值与 _K_SCALE 统一
_KS_MODE = "modulus_thickness"   # ★ Some：Ks=Kt 计算方法（modulus_thickness | equal_kn）
_EXE = None
_CPUS = 4
_MEMORY = "4 gb"
_PARALLEL = 2
_STAGGER = 5.0
_TOL = 0.05
_MAX_ROUNDS = 8
_TN_INIT = 20.0
_TS_INIT = 60.0
_TS_CAP = 150.0
_DISP_DCB = 1.2
_DISP_ENF = 0.5
# ★ 仿真加载位移系数（现行口径）：模型位移 = 峰值位移均值 × 系数。
#   DCB ×1.05（稍过峰值即止）、ENF ×1.0；不再算裂纹扩展后长尾段 → 省大量机时。
_DISP_FACTOR_DCB = 1.05
_DISP_FACTOR_ENF = 1.00
_CUR_CARD = None           # 当前已注入构建器的材料卡（换卡才重置材料缓存）
_EXTERNAL = ()             # 外部只读轮次根（历史结果归档，默认不注入）——
                           # VCCT/CZM 结果沿用 V1 时，Gc/Tn 初值与迭代历史从此读取
_REPORT_HOOK = None        # 工况收敛后刷新汇总报告的回调（run_v1.configure 注入）
_REPORT_LOCK = threading.Lock()   # 并发收敛时汇总刷新串行化
_MAX_THREADS = 16          # 工况级线程上限（线程大部分时间在等作业槽）

_S0 = {"dcb": 0.4, "enf": 0.3}          # 首轮经验灵敏度 dlnP/dlnT（V4 口径）
_ITER_KEY = {"dcb": "Tn", "enf": "Ts"}

# ★★ Gc 能量自洽反演（2026-11-25 定案，探针实证）：
#   · 动机：VCCT ENRRT 裂尖 G 提取值随裂尖构型漂移 ×3（0.357~1.099，无收敛值），
#     不能作为物理量锚定 Gc；CZM 侧对 Gc 响应干净（P_peak ∝ √Gc，探针误差 1~2%）。
#   · 策略：试验峰值为准绳，越峰轮未达 tol 时 Gc ← Gc×(P目标/P实测)²，
#     强度 T 保持不变（下一轮专用 gc_hold，避免 Tn 割线被 Gc 变化污染）。
#     VCCT Gc 降级为迭代初值（不再参与收敛判定口径）。
#   · 开启后 evaluate_czm_round 的 expected_gc 校验解除（Gc 是迭代变量，
#     "轮次 Gc ≠ VCCT Gc"不再是 stale 拒绝理由）。
_GC_INV = False              # 主控 RUN_GC_INV 注入（False = 原口径：Gc 锁定 VCCT 值）
_GC_INV_MAX = 3              # 反演校正次数上限（超出后按原割线继续）
_GC_MIN = 0.02               # Gc 合理区间 N/mm（越界钳制）
_GC_MAX = 20.0
_GC_INV_S_MIN = 0.15         # 强度割线灵敏度阈值：|dlnP/dlnT| 低于它 → 峰值由 Gc 控制
                             # （实测 LC2-AL-DCB 历史轮 s≈0.087，割线外推只会乱跳）
_CROSS_RTOL = 0.01                      # 越峰判据：|δ_peak-δ_final|/|δ_final| > 1%
_FAC_UP_NEAR = 1.3      # ★ |dev|≤10% 时的割线上步限幅（防平坦段
                        #   小斜率把上步顶到 ×2、一脚踏过平坦→陡升转折落进伪响应
                        #   区；实测教训：A/B-CU-ENF-DRY R3(-6%)→R4 ×2 整轮报废）
                        #   （原 _UNCROSS_OVER=1.10 未越峰回落例外已移除——FPZ
                        #   尺寸效应实锤后，未越峰统一按"Ts 过低"升强度推进）

# ★ 曲线未越峰时的自动放大兜底（主控可配：run_v2.RUN_DISP_ESCALATE*）
#   有损伤但 P–δ 峰值落在终点 → 加载位移 × 倍数重跑同一轮（不消耗轮次，最多 2 次）
_DISP_ESCALATE = 1.6                    # 每级放大倍数（1.6 = V4 原口径）
_DISP_ESCALATE_CAP = 5.0                # 放大后位移上限 (mm)

# ★★ 峰值位移预估（R2 起滚动预估；R1 探针作业已移除——20261124 决定）
#   动机：实测 56 轮统计——ENF 峰值平均出现在 30% 增量处（尾段 70% 白算，
#   最差 766 步中峰值在第 43 步）；DCB 69%（收益小，暂不启用）。
#   · R1：按原口径 disp0 全窗口跑，越峰尾段由 peak-watch 杀——探针的
#     截断判据 target/k 与 peak-watch 杀点（P 达目标）重合，独立收益为零
#     （实跑 3×ENF 探针零收益且引入过构建双锁竞态，整体移除）；
#   · R2 起：用上一轮 history 线性段回归斜率（滚动更新）与上轮 delta_peak
#     双估计，取较大者（防截断过头），仍以 disp0 封顶；
#   · 预估任何一步失败 → 退回原口径 disp0（与旧版完全一致）。
_SLOPE_MARGIN = 1.3                     # 刚度估计余量
_PEAK_MARGIN = 1.15                     # 上轮峰值位移余量
_EST_ENF_ONLY = True                    # True=仅 ENF 启用预估（DCB 暂不启用）


def configure(czm_code_dir, out_root, dx=None, relax_len=None,
              output_every=None, history_every=1,
              k_scale=1.0, k_scale_enf=1.0, ks_mode=None, ceiling_gate=None,
              exe=None,
              cpus=4, memory="4 gb", parallel=2, stagger=5.0,
              tol=0.05, max_rounds=8, tn_init=20.0, ts_init=60.0,
              ts_cap=150.0, disp_dcb=1.2, disp_enf=0.5, report_hook=None,
              external_roots=(), disp_factor_dcb=1.05, disp_factor_enf=1.00,
              disp_escalate=1.6, disp_escalate_cap=5.0, guard_scale=1.0,
              peak_watch=False, peak_drop=0.01, peak_min=0.30,
              peak_poll=60.0, peak_confirm=3, gc_inv=None):
    r"""注入路径/资源/迭代参数（主控入口调用一次）。

    report_hook：工况收敛/失败后回填汇总的回调，签名 hook(case)（主控传入）。
    external_roots：外部只读轮次根（历史结果归档）。
    决策：全部从头算 → 默认不注入（隔离开关 run_v2.RUN_USE_V1_HISTORY=False），
    scan_rounds 只扫 V2 本根、轮次编号从 R1 起；若注入则合并扫描（只读），
    V2 新轮次仍写入 _OUT_ROOT，历史/初值/skip 沿用 V1 口径。
    disp_factor_dcb / disp_factor_enf：模型加载位移 = 峰值位移均值 × 系数
    （口径，只算到峰值附近，不算扩展长尾段）。
    disp_escalate / disp_escalate_cap：P–δ 未越过峰值时的位移放大兜底
    （每级 ×倍数、位移上限 mm、最多 2 次、不消耗轮次）。
    """
    global _CB, _CR, _OUT_ROOT, _DX, _RELAX_LEN, _OUTPUT_EVERY, _HISTORY_EVERY
    global _K_SCALE, _K_SCALE_ENF, _KS_MODE, _CEILING_GATE
    global _EXE, _CPUS, _MEMORY, _PARALLEL, _STAGGER
    global _TOL, _MAX_ROUNDS, _TN_INIT, _TS_INIT, _TS_CAP, _DISP_DCB, _DISP_ENF
    global _CUR_CARD, _REPORT_HOOK, _EXTERNAL
    global _DISP_FACTOR_DCB, _DISP_FACTOR_ENF, _DISP_ESCALATE, _DISP_ESCALATE_CAP
    global _PW_ENABLED
    if czm_code_dir not in sys.path:
        sys.path.insert(0, czm_code_dir)
    import czm_v3_builder
    import czm_v3_run
    _CB, _CR = czm_v3_builder, czm_v3_run
    _OUT_ROOT = out_root
    _DX = dx
    _RELAX_LEN = relax_len
    _OUTPUT_EVERY = output_every
    _HISTORY_EVERY = history_every
    _K_SCALE = k_scale
    _K_SCALE_ENF = k_scale_enf
    _KS_MODE = ks_mode or _KS_MODE
    _CEILING_GATE = ceiling_gate or _CEILING_GATE
    _EXE = exe
    _CPUS = int(cpus)
    _MEMORY = memory
    _PARALLEL = int(parallel)
    _STAGGER = float(stagger)
    _TOL = float(tol)
    _MAX_ROUNDS = int(max_rounds)
    _TN_INIT = float(tn_init)
    _TS_INIT = float(ts_init)
    _TS_CAP = float(ts_cap)
    _DISP_DCB = float(disp_dcb)
    _DISP_ENF = float(disp_enf)
    _DISP_FACTOR_DCB = float(disp_factor_dcb)
    _DISP_FACTOR_ENF = float(disp_factor_enf)
    _DISP_ESCALATE = float(disp_escalate)
    _DISP_ESCALATE_CAP = float(disp_escalate_cap)
    _EV.GUARD_SCALE = float(guard_scale)   # ENF 伪响应护栏缩放（1.0=原策略）
    if gc_inv is not None:
        global _GC_INV
        _GC_INV = bool(gc_inv)             # Gc 能量自洽反演策略开关
        _EV.GC_INV = _GC_INV               # 报表/统计层同口径（共享模块实例）
    _REPORT_HOOK = report_hook
    _EXTERNAL = tuple(r for r in (external_roots or ()) if r)
    os.makedirs(out_root, exist_ok=True)
    os.makedirs(os.path.join(out_root, "迭代记录"), exist_ok=True)
    _CUR_CARD = None
    _CB.configure(czm_root=_OUT_ROOT, mat_card=None,
                  k_scale=_K_SCALE, k_scale_enf=_K_SCALE_ENF,
                  ks_mode=_KS_MODE)
    _CR.configure(out_root=_OUT_ROOT, cpus=_CPUS, memory=_MEMORY,
                  double=True, exe=_EXE, parallel=_PARALLEL, stagger=_STAGGER,
                  peak_watch=peak_watch, peak_drop=peak_drop,
                  peak_min=peak_min, peak_poll=peak_poll,
                  peak_confirm=peak_confirm)
    _PW_ENABLED = bool(peak_watch)


def _ensure_card(card, case=None):
    """★ 必须在 v2_sched.gen_lock() 内调用：换材料卡（含材料缓存失效）。

    ★ 4b：case（新链路工况 dict）带 materials 时同步参数化构建器
    REQUIRED_MATERIALS（AL/CFRP_PLY/SI 等），缓存键含名单防止错配。
    """
    global _CUR_CARD
    req = tuple((case or {}).get("materials") or ())
    key = (card, req)
    if _CUR_CARD == key:
        return
    _CB._MATERIALS = None                 # 材料卡缓存失效
    if req:
        _CB.set_required_materials(req)
    _CB.configure(czm_root=_OUT_ROOT, mat_card=card,
                  k_scale=_K_SCALE, k_scale_enf=_K_SCALE_ENF,
                  ks_mode=_KS_MODE)
    _CUR_CARD = key


# ---------------------------------------------------------------------------
# 轮次扫描 / 历史
# ---------------------------------------------------------------------------
def scan_rounds(base):
    r"""扫描 <OUT_ROOT>\CZM 与外部只读根（V1）下 <base>-R<n> 轮次文件夹。

    V1 轮次（external_roots）只读合并：meta/summary 供 read_converged 与
    迭代历史构建沿用；其 sta 检查在本根必然 miss → 记 missing（read_converged
    起不要求 sta=completed，宽判/越峰轮次照常可用）。
    """
    rounds = []
    seen = set()
    for root in (_OUT_ROOT,) + _EXTERNAL:
        if not os.path.isdir(root):
            continue
        for fn in sorted(os.listdir(root)):
            m = re.match("^" + re.escape(base) + r"-R(\d+)$", fn)
            if not m:
                continue
            rnd = int(m.group(1))
            if rnd in seen:                       # 本根（V2）优先于外部根（V1）
                continue
            seen.add(rnd)
            d = os.path.join(root, fn)
            meta = summ = None
            mp = os.path.join(d, "meta.json")
            sp = os.path.join(d, "run", fn + "_extract_summary.json")
            if os.path.isfile(mp):
                with open(mp, "rb") as f:
                    meta = _load_json(f.read())
            if os.path.isfile(sp):
                with open(sp, "rb") as f:
                    summ = _load_json(f.read())
            rounds.append({"rnd": rnd, "dir": d, "name": fn,
                           "meta": meta, "summary": summ, "v1": root != _OUT_ROOT,
                           "sta": _CR.check_sta(fn)[0]})
    return sorted(rounds, key=lambda r: r["rnd"])


def _load_json(data):
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return json.loads(data.decode(enc))
        except (UnicodeDecodeError, ValueError):
            continue
    return None


def _iter_T(entry, mode):
    cz = (entry.get("meta") or {}).get("czm") or {}
    return cz.get(_ITER_KEY[mode])


def _crossed_peak(summ):
    """P–δ 是否已越过单调峰值（统一评价器口径）。"""
    return _EV.crossed_peak(summ, _CROSS_RTOL)


def _slope_from_history(name, mode):
    """从轮次 history csv 线性段回归刚度 k = ΔP/Δδ（B03：严格复用提取器 P–δ 口径）。

    · 列显式锁定（history 宽表由提取器按 hist_order 写出；口径经
      v2_result_eval.history_curve 唯一来源，2026-11-25 起力/位移提取点 = 加载点）：
      ENF δ=|U2_LOAD|、P=|RF2_LOAD|（加载点反力）；
      DCB δ=|U2_RP_UP|（加载点 RP_UP）、P=|RF2_RP_UP|（加载端反力）。
    · 回归窗口取前 min(12, n/4) 行（起裂前线性段）；拒绝缺失/非有限值（不补
      0 冒充观测）、零位移跨度与负 k；列缺失/不合口径返回 None。
    """
    h = os.path.join(_OUT_ROOT, name, "run", name + "_extract_history.csv")
    if not os.path.isfile(h):
        return None
    pts = _EV.history_curve(h, mode)      # P–δ 口径唯一来源（评价器 IO 助手）
    if pts is None:
        print("[estimate] [warn] %s history 缺少口径列（列序变化不再按首个"
              " U2_ 字段猜测），斜率不可用" % name)
        return None
    if len(pts) < 3:
        return None
    pts = pts[:min(12, max(4, len(pts) // 4))]
    n = len(pts)
    if n < 3:
        return None
    if pts[-1][0] - pts[0][0] <= 0:       # 零位移跨度（异常输出）→ 拒绝
        return None
    su = sum(p[0] for p in pts)
    sp = sum(p[1] for p in pts)
    suu = sum(p[0] * p[0] for p in pts)
    sup = sum(p[0] * p[1] for p in pts)
    den = n * suu - su * su
    if den <= 0:
        return None
    k = (n * sup - su * sp) / den
    return k if k > 1e-9 else None


def _meta_fp(meta, card):
    """模型兼容指纹（C02/A04）：材料卡内容 + meta 稳定字段（网格/叠层/几何/
    位移/relax）摘要；不含迭代 T（T 属迭代参数，单独随 attempt 记录）。
    用于 attempt 输入标识与依赖来源绑定；构造失败返回空（不留假指纹）。"""
    import hashlib
    try:
        h = hashlib.md5()
        if card and os.path.isfile(card):
            with open(card, "rb") as f:
                h.update(f.read())
        stable = {k: (meta or {}).get(k) for k in sorted(meta or {})
                  if k != "name" and (meta or {}).get(k) is not None}
        h.update(json.dumps(stable, sort_keys=True, default=str).encode("utf-8"))
        return "czm-fp-1:" + h.hexdigest()[:16]
    except Exception:
        return ""


def _estimate_disp(mode, base, rnd, target, disp0):
    """峰值位移预估（ENF）：返回截断位移；None = 用原口径 disp0。

    R2 起滚动预估（上轮 history 线性段斜率 + 上轮 delta_peak 双估计）；
    R1 无历史 → 原口径（R1 探针作业已移除：截断判据 target/k 与 peak-watch
    杀点重合、实跑零收益且引入过构建双锁竞态，越峰尾段由 peak-watch 杀）。
    """
    if _EST_ENF_ONLY and mode != "enf":
        return None
    est1 = est2 = None
    prev = "%s-R%d" % (base, rnd - 1)
    prev_hist = os.path.join(_OUT_ROOT, prev, "run",
                             prev + "_extract_history.csv")
    if rnd <= 1 or not os.path.isfile(prev_hist):
        print("[estimate] 第 %d 轮无滚动历史%s → 保持原口径 δ=%.4g mm"
              % (rnd, "" if rnd <= 1 else "（上轮 history 缺失）", disp0))
        return None
    k = _slope_from_history(prev, mode)
    if k:
        est1 = target / k * _SLOPE_MARGIN
    summ = _read_summary(prev) or {}
    dp = summ.get("delta_peak")
    if dp:
        dp = abs(float(dp))     # ENF 向下加载为负，取位移幅值
        est2 = dp * _PEAK_MARGIN
    print("[estimate] 上一轮（%s）线性段 k=%s → 斜率估计 %s；"
          "峰值 δ=%s → 峰值估计 %s"
          % (prev, ("%.4g" % k) if k else "-",
             ("%.4g mm" % est1) if est1 else "-",
             ("%.4g mm" % dp) if dp else "-",
             ("%.4g mm" % est2) if est2 else "-"))
    cands = [e for e in (est1, est2) if e and e > 0]
    if not cands:
        print("[estimate] 预估不可用 → 保持原口径 δ=%.4g mm" % disp0)
        return None
    est = min(max(cands), disp0)
    if est >= disp0 * 0.98:
        print("[estimate] 预估 %.4g ≥ 原口径 %.4g → 不截断" % (est, disp0))
        return None
    print("[estimate] 第 %d 轮位移截断：δ=%.4g mm（原 %.4g，预计省 %.0f%% 增量）"
          % (rnd, est, disp0, (1 - est / disp0) * 100))
    return est


def _cap_allow(lefm_cap, target):
    r"""ENF 伪响应护栏允许上限（A08：实现收敛到统一评价器，策略说明见其 cap_allow）。

    max(1.02×VCCT 稳态峰值, 1.05×实测目标 P)——修复背景：
    ENF 目标 P 普遍贴近 VCCT 稳态峰值，单用 1.02×cap 会把偏差已达标的结果
    误判为伪响应并引发"回退初值→复现→再被剔"死循环（典型 A-CU-ENF-WET R1）。
    """
    return _EV.cap_allow(lefm_cap, target)


def read_converged(base, mode, target, tol=None, tn_ref=None, lefm_cap=None,
                   v2_only=False, cur_bands=None, expected_gc=None):
    """读取该模式已收敛轮次：返回 (T,rnd,P,dev,acceptance)，无结果为 None。

    A03：判定收敛到统一评价器 v2_result_eval.evaluate_czm_round（越峰 +
    偏差 ≤ tol + ENF 依赖 Tn/护栏 + 网格一致性），与逐轮 CSV/报表同口径。
    放宽：不再要求 sta=completed（宽判 accepted_wide）。
    A04：cur_bands 提供时，网格不一致的轮次不作为收敛候选（旧模型响应
    不可比）；V1 历史轮次仅在 v2_only=False 时可作来源（待核验）。
    """
    tol = _TOL if tol is None else tol
    evals = []
    for r in scan_rounds(base):
        if v2_only and r.get("v1"):
            continue
        e = _EV.evaluate_czm_round(r, mode, target, tol=tol, tn_ref=tn_ref,
                                   lefm_cap=lefm_cap, cur_bands=cur_bands,
                                   expected_gc=expected_gc)
        if e["mesh_ok"] is not True:
            continue                      # 网格不一致/待核验 → 不作收敛候选
        evals.append(e)
    pick = _EV.select_result(evals)
    if pick is None:
        return None
    # 第 5 元 = acceptance（C01/C02：调用方可区分正式接受与 V1 参考）
    return pick["T"], pick["rnd"], pick["P"], pick["dev"], pick["acceptance"]


def next_T(hist, target, mode):
    """由历史 (T, P) 序列给出下一轮参数 (T_next, s)：log-log 割线 + 限幅。"""
    t_l, p_l = hist[-1]
    if not (p_l and p_l > 0 and t_l and t_l > 0):
        return None, None
    s = _S0[mode]
    if len(hist) >= 2:
        t_p, p_p = hist[-2]
        if (p_p and p_p > 0 and t_p and t_p > 0
                and abs(math.log(t_l) - math.log(t_p)) > 1e-9):
            s_sec = (math.log(p_l) - math.log(p_p)) / (math.log(t_l) - math.log(t_p))
            if 0.05 <= s_sec <= 5.0:
                s = s_sec
    fac = (target / p_l) ** (1.0 / s)
    # ★ 上步限幅按 |dev| 分档：贴着目标（|dev|≤10%）时上步
    #   最多 ×1.3；远离目标（|dev|>10%）与下步保持原 [0.5, 2] 口径。
    if fac > 1.0 and abs(p_l / target - 1.0) <= 0.10:
        fac = min(fac, _FAC_UP_NEAR)
    fac = min(max(fac, 0.5), 2.0)
    return min(max(t_l * fac, 0.5), 900.0), s


# ---------------------------------------------------------------------------
# 迭代记录 CSV（每轮后整体重写，同 V4 口径）
# ---------------------------------------------------------------------------
_CSV_COLS = ["轮次", "作业文件夹", "作业状态",
             "输入_Tn_MPa", "输入_Ts_MPa", "输入_Tt_MPa",
             "输入_Kn_MPa/mm", "输入_Ks_MPa/mm",
             "输入_Gc_Nmm",
             "输入_加载位移_mm", "输入_dx_mm",
             "输出_峰值P_Nmm", "输出_峰值位移delta_mm", "输出_末端位移_mm",
             "输出_ALLVD_Nmm", "输出_ALLVD比GcA",
             "输出_ALLSD_Nmm", "输出_ALLSD比GcA",
             "输出_E_bal", "输出_CSDMG_max", "输出_CSDMG_at_peak",
             "输出_损伤节点数", "输出_中段损伤节点数",
             "判定_目标P_Nmm", "判定_Pmax比目标", "判定_偏差", "判定_灵敏度s",
             "判定_是否收敛", "备注"]


def _fmt(v, pct=False):
    if v is None or v == "":
        return ""
    if pct and v != "":
        return "%.2f%%" % (v * 100.0)
    if isinstance(v, float):
        return "%.6g" % v
    return str(v)


def write_round_csv(mode, base, target, s_last=None, tn_ref=None,
                    lefm_cap=None, cur_bands=None, expected_gc=None):
    r"""重写该工况该模式的迭代记录 CSV：<OUT>\CZM\迭代记录\<base>_<MODE>.csv。

    A03：判定_是否收敛列改用统一评价器（越峰 + 偏差 + ENF 依赖/护栏 + 网格
    一致性），与 read_converged/V2_summary/统计口径一致；网格不一致或依赖
    过期的轮次不再写"是"，备注给出原因。
    """
    rounds = scan_rounds(base)
    s0 = s_last or _S0[mode]
    prev_tp = None
    rows = []
    for r in rounds:
        cz = (r["meta"] or {}).get("czm") or {}
        summ = r["summary"]
        t = _iter_T(r, mode)
        p = summ.get("P_peak") if summ else None
        if p and p > 0:
            if prev_tp is None:
                s = s0
            else:
                t_p, p_p = prev_tp
                if p_p and t_p and abs(math.log(t) - math.log(t_p)) > 1e-9:
                    s_sec = (math.log(p) - math.log(p_p)) / (math.log(t) - math.log(t_p))
                    s = s_sec if 0.05 <= s_sec <= 5.0 else s0
                else:
                    s = s0
            prev_tp = (t, p)
        else:
            s = None
        e = _EV.evaluate_czm_round(r, mode, target, tol=_TOL, tn_ref=tn_ref,
                                   lefm_cap=lefm_cap, cur_bands=cur_bands,
                                   expected_gc=expected_gc)
        # 与 read_converged 同口径：网格一致（mesh_ok True）才算收敛；
        # 待核验（缺 x_bands）/不一致 → 否（历史轮次仅作初值来源）
        converged = e["converged"] and e["mesh_ok"] is True
        dev = e["dev"]
        # 被杀轮的 P_max/目标P：从 peak_watch.json 读（与 summary.P_peak 同值）
        pw_path = os.path.join(r["dir"], "run", r["name"] + "_peak_watch.json")
        is_kill = bool(r.get("peak_kill")) or os.path.isfile(pw_path)
        pmr = None
        if is_kill and os.path.isfile(pw_path):
            try:
                with open(pw_path, "rb") as f:
                    pw = _load_json(f.read()) or {}
                pmx, ptgt = pw.get("p_max"), pw.get("target_p")
                if _EV.is_num(pmx) and _EV.is_num(ptgt) and ptgt > 0:
                    pmr = float(pmx) / float(ptgt)
            except (OSError, ValueError, TypeError):
                pass
        note = "[V1 历史，仅作初值]" if r.get("v1") else ""
        if is_kill:
            if pmr is not None:
                note += ("peak_kill（P_max/target=%.1f%%；P_max/杀时P/δ 见 "
                         "run\\%s_peak_watch.json）; " % (pmr * 100.0, r["name"]))
                if pmr < 0.90:
                    note += "疑似误杀（P_max 仅达目标 %.1f%%）; " % (pmr * 100.0)
            else:
                note += "peak_kill（越峰即杀，P_max/杀时P/δ 见 run\\%s_peak_watch.json）; " % r["name"]
        if summ and not _crossed_peak(summ):
            note += "未越过峰值; "
        if summ and summ.get("ALLSD_over_GcA") is not None \
                and summ["ALLSD_over_GcA"] >= 0.05:
            note += "ALLSD/GcA>=5%; "
        if r["sta"] != "completed":
            note += "求解未完成（已越峰计入历史）" if (summ and p) else "求解未完成"
        if e["mesh_ok"] is False:
            note += "网格与当前分段表不一致（仅对照，不参与判定）; "
        elif e["mesh_ok"] is None and not r.get("v1"):
            note += "网格信息缺失待核验; "
        if e["acceptance"] == _EV.ACC_CANDIDATE and converged is False \
                and e["P"] is not None:
            note += "候选值（未达收敛判据）; "
        if _EV.R_CAP_REJECT in e["reasons"]:
            note += "P 超 LEFM 护栏上限（伪响应，不计入历史）; "
        if _EV.R_EBAL_REJECT in e["reasons"]:
            note += "ENF 能量平衡越界（E_bal=%s，疑似伪峰）; " % _fmt(e["energy_balance"])
        if _EV.R_TN_MISMATCH in e["reasons"]:
            note += "Tn 与当前 DCB 收敛值不一致; "
        if e["acceptance"] == _EV.ACC_WIDE:
            note += "宽判收敛（未完算但越峰且偏差达标）"
        rows.append([
            r["rnd"], r["name"], r["sta"],
            _fmt(cz.get("Tn")), _fmt(cz.get("Ts")), _fmt(cz.get("Tt")),
            _fmt(cz.get("Kn")), _fmt(cz.get("Ks")), _fmt(cz.get("Gc")),
            _fmt((r["meta"] or {}).get("disp")), _fmt((r["meta"] or {}).get("dx")),
            _fmt(p), _fmt(summ.get("delta_peak") if summ else None),
            _fmt(summ.get("delta_final") if summ else None),
            _fmt(summ.get("ALLVD") if summ else None),
            _fmt(summ.get("ALLVD_over_GcA") if summ else None),
            _fmt(summ.get("ALLSD") if summ else None),
            _fmt(summ.get("ALLSD_over_GcA") if summ else None),
            _fmt(e["energy_balance"]),
            _fmt(summ.get("CSDMG_max") if summ else None),
            _fmt(summ.get("CSDMG_at_peak") if summ else None),
            _fmt(summ.get("n_damaged_nodes") if summ else None),
            _fmt(summ.get("n_damaged_mid") if summ else None),
            _fmt(target), _fmt(pmr), _fmt(dev, pct=True), _fmt(s),
            "是" if converged else "否", note.strip("; "),
        ])
    path = os.path.join(_OUT_ROOT, "迭代记录", "%s_%s.csv" % (base, mode.upper()))

    def _do_write(target):
        with open(target, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(_CSV_COLS)
            w.writerows(rows)

    ok = v2_sched.safe_write(path, _do_write)   # A11：原子写；占用时明确"未发布"
    if ok:
        print("[csv] %s（%d 轮）" % (path, len(rows)))
    else:
        print("[csv] 未发布（保留上份）：%s" % path)
    return path


# ---------------------------------------------------------------------------
# 单工况迭代
# ---------------------------------------------------------------------------
def _summary_path(name):
    return os.path.join(_OUT_ROOT, name, "run", name + "_extract_summary.json")


def _iterate(case, card, mode, gc, target, stacks, tn_dcb=None,
             lefm_cap=None, s_last=None):
    """单工况单模式迭代（DCB 迭 Tn / ENF 迭 Ts），返回结果 dict。

    status: skip（已收敛）/ converged / fail。
    """
    base = case["czm_base"]
    # 加载位移 = 峰值位移均值 × 系数（DCB 1.05 / ENF 1.0；缺失时用预设兜底）
    disp0 = case.get("target_disp") or (_DISP_DCB if mode == "dcb" else _DISP_ENF)
    disp0 *= (_DISP_FACTOR_DCB if mode == "dcb" else _DISP_FACTOR_ENF)

    # 当前工况分段表（None = core/far 两档）；V2 轮次网格一致性判据
    # ★ 4b：新链路按案例几何现算（get_case_x_bands），旧链路查静态 X_BANDS
    cur_bands = v2_cases.get_case_x_bands(case)
    if _DX:
        cur_bands = None
    cur_bands_j = ([list(b) for b in cur_bands] if cur_bands else None)

    def _bands_of(r):
        return ((r["meta"] or {}).get("x_bands") if not r.get("v1") else None)

    # —— 跳过检查：V2 本根已有收敛轮次 且 网格与当前分段表一致 → 跳过（规则 7）。
    #   V1 历史轮次只作初值/外推来源；V2 收敛轮若网格不同（如 SA 改 UA），
    #   响应不可比 → 不算收敛，换新轮次号重算（旧轮保留作对照）。
    got = read_converged(base, mode, target, tn_ref=tn_dcb, lefm_cap=lefm_cap,
                         v2_only=True, cur_bands=cur_bands_j,
                         expected_gc=(None if _GC_INV else gc))
    if got:
        conv = next((r for r in scan_rounds(base)
                     if not r.get("v1") and r["rnd"] == got[1]), None)
        if conv and _bands_of(conv) == cur_bands_j:
            t, rnd, p, dev = got[:4]
            print("[skip] %s：第 %d 轮已收敛（%s=%g，P=%.4g，偏差 %.2f%%），跳过"
                  % (base, rnd, _ITER_KEY[mode], t, p, dev * 100))
            return {"status": "skip", "T": t, "rnd": rnd, "dev": dev}
        print("[iterate] V2 收敛轮 R%d 网格不同（%s ≠ 当前 %s）→ 忽略，重算"
              % (got[1], ((conv or {}).get("meta") or {}).get("x_bands"), cur_bands_j))

    rounds = scan_rounds(base)
    # —— 历史（A04）：统一评价器过滤——P/T 有效 + 越峰 +（ENF）Tn 一致 +
    #   未超 LEFM 上限 + 网格与当前一致（旧网格响应不再混入当前模型割线；
    #   未完算但越峰的轮次照常计入，规则 8 放宽）
    hist = []
    n_cap_rej = 0                            # 被伪响应护栏剔除的轮数（死循环防线）
    for r in rounds:
        e = _EV.evaluate_czm_round(r, mode, target, tol=_TOL, tn_ref=tn_dcb,
                                   lefm_cap=lefm_cap, cur_bands=cur_bands_j,
                                   expected_gc=(None if _GC_INV else gc))
        if e["acceptance"] == _EV.ACC_REJECTED:
            if _EV.R_TN_MISMATCH in e["reasons"]:
                print("[iterate] 跳过第 %d 轮历史：Tn 与当前 DCB 收敛值 %g 不一致"
                      % (r["rnd"], tn_dcb if tn_dcb is not None else 0.0))
            if _EV.R_CAP_REJECT in e["reasons"]:
                n_cap_rej += 1
                print("[iterate] 跳过第 %d 轮历史：P=%.4g > LEFM 护栏上限"
                      "（= max(1.02×VCCT 峰值, 1.05×目标 P)，伪响应）"
                      % (r["rnd"], e.get("P") or 0.0))
            if _EV.R_MESH_MISMATCH in e["reasons"]:
                print("[iterate] 跳过第 %d 轮历史：网格与当前分段表不一致"
                      % r["rnd"])
            continue
        # ★ 未越峰轮次一律不入割线历史（与在线迭代器同口径）：FPZ 尺寸效应
        #   下未越峰 = Ts 过低（软化区巨大、裂纹无法脆性起裂），其 P_final 是
        #   结构弹性/大挠度爬升值，与 Ts 弱相关——拿它当割线点会把迭代拉向
        #   无峰区死循环（20261124 实跑 3×ENF，Ts 被压到 0.7~1.0 全程无峰）。
        #   原"未越峰但 P>1.10×目标按下界点入历史"例外已随在线分支一并移除
        #   （P_final 超目标是峰后大挠度伪载荷；真伪响应由 cap_reject 拦截）。
        if e["P"] is None or e["T"] is None or not e["crossed"]:
            continue                          # 缺值/未越峰：不构成有效历史点
        if not r.get("v1") and e["mesh_ok"] is not True:
            # C02：V2 轮次网格待核验（缺 x_bands）→ 响应不可比，不入当前割线
            print("[iterate] 跳过第 %d 轮历史：网格信息缺失待核验（不入当前割线）"
                  % r["rnd"])
            continue
        hist.append((e["T"], e["P"]))

    # —— 本轮编号：只看 V2 本根轮次（续算/重跑）；本根为空但有 V1 历史时，
    #   从 V1 最后一轮之后续编（文件夹名连续，V1 轮次位于 external 根不冲突）。
    #   最后 V2 轮"完算但网格不同"→ 同样换新编号（旧轮保留，不覆盖对照结果）
    v2_rnds = [r["rnd"] for r in rounds if not r.get("v1")]
    if v2_rnds:
        last = max(v2_rnds)
        last_r = next((r for r in rounds if not r.get("v1")
                       and r["rnd"] == last), None)
        last_done = bool(last_r and last_r["sta"] == "completed"
                         and last_r["summary"])
        stale_mesh = bool(last_r) and _bands_of(last_r) != cur_bands_j
        rnd = last + 1 if (last_done or stale_mesh) else last
    else:
        rnd = max((r["rnd"] for r in rounds), default=0) + 1

    print("=" * 60)
    print("[iterate] %s | %s | 目标 P=%.4g N/mm | δ=%.4g mm | Gc=%.6g | 容差=%.0f%%"
          % (base, mode.upper(), target, disp0, gc, _TOL * 100))
    n_v1 = sum(1 for r in rounds if r.get("v1"))
    print("[iterate] 已有轮次 V2:%s + V1 历史:%d，从第 %d 轮开始，上限 %d 轮"
          % (v2_rnds or "无", n_v1, rnd, _MAX_ROUNDS))
    print("=" * 60)

    last_t_tried = None                       # ★ 上一轮实际求解的 T（含未入历史轮）
    gc_hold = None                            # ★ Gc 反演轮：下一轮强度保持值
    n_gc_inv = 0                              # Gc 反演已用次数
    _gc_inv_note = None                       # 本轮 attempt 的反演标注（跨轮持久）
    while rnd <= _MAX_ROUNDS:
        if gc_hold is not None:
            # ★ Gc 能量反演轮：强度保持上一轮值（Gc 单变量缩放，P∝√Gc 实测律）。
            #   不走 Tn 割线——历史点的 (T,P) 对应旧 Gc，外推会拉错方向。
            t_next = gc_hold
            s = None
            gc_hold = None
            print("[iterate] 本轮 %s 保持 %g MPa（Gc 反演轮，P∝√Gc 单变量缩放）"
                  % (_ITER_KEY[mode], t_next))
        elif hist:
            t_next, s = next_T(hist, target, mode)
            if t_next is None:
                return {"status": "fail", "reason": "历史数据无法外推（P 无效）"}
            if mode == "enf" and t_next > _TS_CAP:
                print("[iterate] 割线外推 %s=%.4g 超过安全上限 %.4g → 钳制"
                      % (_ITER_KEY[mode], t_next, _TS_CAP))
                t_next = float(_TS_CAP)
            if (last_t_tried is not None
                    and abs(t_next / last_t_tried - 1.0) < 0.01):
                # ★ 死循环防线：上一轮同参数未入历史（如被 LEFM
                #   护栏拒绝）→ 历史不变、割线复算出同一参数 → 无限复现。
                print("[iterate] [warn] 割线复算 %s=%g 与上一轮相同（该轮未入"
                      "历史）→ 死循环防线，改为 ×0.8 下探"
                      % (_ITER_KEY[mode], t_next))
                t_next = max(last_t_tried * 0.8, 0.5)
            # ★ 低灵敏度改道（Gc 能量反演）：割线灵敏度 |dlnP/dlnT| 低于阈值 →
            #   峰值 P 由 Gc 控制而非强度（实测 LC2-AL-DCB 历史轮 s≈0.087，
            #   5 个 Tn 点 P 仅在 8.4~9.3 间漂移）→ 放弃割线外推，直接按
            #   P∝√Gc 实测缩放律反演 Gc，强度保持最后历史点。
            if (_GC_INV and n_gc_inv < _GC_INV_MAX and s is not None
                    and abs(s) < _GC_INV_S_MIN):
                t_l, p_l = hist[-1]
                if p_l and p_l > 0 and abs(p_l - target) / target > _TOL:
                    f = min(max((target / p_l) ** 2, 1.0 / 3.0), 3.0)
                    gc_new = min(max(gc * f, _GC_MIN), _GC_MAX)
                    if abs(gc_new / gc - 1.0) > 0.02:
                        n_gc_inv += 1
                        print("[iterate] [gc-inv] 割线灵敏度 |s|=%.3f < %.2f"
                              "（峰值由 Gc 控制）→ 直接 Gc 反演: Gc %.6g ×%.4f "
                              "→ %.6g N/mm（%s=%g 保持不变，第 %d/%d 次）"
                              % (abs(s), _GC_INV_S_MIN, gc, f, gc_new,
                                 _ITER_KEY[mode], t_l, n_gc_inv, _GC_INV_MAX))
                        gc = gc_new
                        t_next = t_l
                        s = None
                        _gc_inv_note = ("Gc 能量反演 ×%.3f（P∝√Gc，低灵敏度改道，"
                                        "%s 保持不变）" % (f, _ITER_KEY[mode]))
        else:
            if n_cap_rej:
                # 历史点全被伪响应护栏剔除 → 若继续按初值重跑，参数与上一轮完全相同，
                # 求解结果必然复现，形成"跑一轮→被剔→回退初值"的死循环（会白烧数小时/轮）
                return {"status": "fail",
                        "reason": ("已有 %d 轮历史但全部被 LEFM 伪响应护栏剔除"
                                   "（P > max(1.02×VCCT 峰值, 1.05×目标 P)），"
                                   "按初值重跑只会复现旧结果，需人工检查该工况"
                                   "（VCCT 峰值与实测目标 P 是否相容）") % n_cap_rej}
            # ★ 4b：初值优先取 cases 表 czm_init（Tn/Ts 按模式；如 LC2 胶 A
            # Tn=19.6/Ts=18.3、LC3 Tn=0.5），无配置值时回落全局预设
            _ci = case.get("czm_init") or {}
            _t0 = _ci.get("Tn" if mode == "dcb" else "Ts")
            t_next = float(_t0) if _t0 else \
                (_TN_INIT if mode == "dcb" else _TS_INIT)
            s = _S0[mode]
            if mode == "enf" and t_next > _TS_CAP:
                # A14：初值同样受 Ts 安全上限约束（不得绕过 cap）
                print("[iterate] 初值 %s=%.4g 超过安全上限 %.4g → 钳制"
                      % (_ITER_KEY[mode], t_next, _TS_CAP))
                t_next = float(_TS_CAP)
        locked = _CB.locked_params(mode, tn=tn_dcb)
        name = "%s-R%d" % (base, rnd)
        d_disp = disp0
        est_disp = None                       # B04：本轮是否使用了位移截断（原位移口径另存 disp0）
        # ★ 峰值位移预估（ENF）：R1 原口径 / R2 起滚动双估计 → 截断 disp
        _est = _estimate_disp(mode, base, rnd, target, disp0)
        if _est is not None and _est < disp0:
            est_disp = d_disp
            d_disp = _est
        print("[iterate] 第 %d 轮: %s=%g MPa（锁死 %s）| 灵敏度 s=%s"
              % (rnd, _ITER_KEY[mode], t_next,
                 ",".join("%s=%g" % kv for kv in sorted(locked.items())),
                 ("%.3g" % s) if s else "-"))
        last_t_tried = t_next                 # ★ 本轮实际求解的 T（防线基准）

        # —— 曲线未越峰时的自动处理（不消耗轮次，同 V4 口径）
        summ = {}
        n_disp = n_escal = 0
        att_kind, att_parent, att_reason = \
            (("gc_inversion", None, _gc_inv_note) if _gc_inv_note
             else ("formal", None, ""))          # 记录层（批次二；Gc 反演轮带标注）
        while True:
            tn = t_next if mode == "dcb" else locked["Tn"]
            ts = t_next if mode == "enf" else locked["Ts"]
            watch_info = {}                  # peak watch：越峰杀求解器详情（每 attempt 重置）
            from v2_cases import apply_case_model
            with v2_sched.gen_lock():           # 构建临界区（builder 单例）
                _ensure_card(card, case)
                cfg = _CB.make_czm_config(mode, rnd, tn, ts, gc, disp=d_disp,
                                          dx=_DX, output_every=_OUTPUT_EVERY,
                                          history_every=_HISTORY_EVERY,
                                          relax=_RELAX_LEN,
                                          roller=(False if mode == "enf" else None),
                                          t_ad=case.get("t_ad"))
                apply_case_model(cfg, case, stacks)   # 新旧双路径（几何/叠层/分段表）
                cfg["name"] = name              # 覆盖基准命名 → 工况轮次命名
                v2_sched.check_activity_evidence(_OUT_ROOT, base)
                inp, meta = _CB.build_and_write(cfg)
            print("[generate] %s | %s=%g %s=%g Gc=%g | 单元 %d | dx=%.4g | δ=%g mm"
                  % (os.path.basename(inp), _ITER_KEY[mode], t_next,
                     "Tn" if mode == "enf" else "Ts",
                     tn if mode == "enf" else ts, gc,
                     meta["n_elements"], meta["dx"], meta["disp"]))
            # 记录层（批次二）：一次求解提交 = 一条 attempt 明细
            disp_used = d_disp
            att_params = {"Tn": tn, "Ts": ts, "Tt": locked.get("Tt"),
                          "Gc": gc, "disp": disp_used}
            aid = _STORE.begin_attempt(
                case["spec"], "CZM-" + mode.upper(), kind=att_kind, rnd=rnd,
                params=att_params, parent=att_parent, reason=att_reason,
                job_dir=os.path.join(_OUT_ROOT, name), fp=_meta_fp(meta, card),
                policy=_EV.POLICY_VERSION)

            def _att_end(next_action, dev=None, acceptance=None,
                         _aid=aid, _p=att_params, _name=name):
                res = {"solve_rc": rc, "sta": state, "extract_rc": xrc,
                       "peak_kill": bool(watch_info.get("triggered"))}
                if watch_info.get("triggered"):
                    res["peak_watch"] = {k: watch_info.get(k) for k in
                                         ("p_max", "p_kill", "delta_kill",
                                          "n_frames")}
                res.update({k: summ.get(k) for k in
                            ("P_peak", "delta_peak", "delta_final")})
                res["crossed"] = _crossed_peak(summ) if summ else None
                if dev is not None:
                    res["dev"] = dev
                # C01/C05：attempt 终态携带统一评价器的最终接受结论（不再留空）
                if acceptance:
                    res["acceptance"] = acceptance
                _STORE.end_attempt(_aid, result=res, params=_p,
                                   next_action=next_action,
                                   job_dir=os.path.join(_OUT_ROOT, _name))
            with _STORE.attempt_guard(aid), v2_sched.job_slot():
                v2_sched.job_begin("CZM", name)
                t_j = time.time()
                # ★ peak watch（越峰即杀）：轮次求解挂 .dat 监控
                if _PW_ENABLED:
                    watch_info["target_p"] = target
                rc, _jd = _CR.run_job(name,
                                      watch_info=watch_info if _PW_ENABLED else None)
                state = _CR.check_sta(name)[0]
                if watch_info.get("triggered"):
                    print("[iterate] [peak-watch] 第 %d 轮确认越峰（P_max=%.4g，"
                          "杀时 P=%.4g，δ=%.4g），求解器已提前终止——按宽判口径评价"
                          % (rnd, watch_info.get("p_max") or 0.0,
                             watch_info.get("p_kill") or 0.0,
                             watch_info.get("delta_kill") or 0.0))
                # A02：接收提取返回码——失败（旧产物已清除后仍未生成 summary）
                # 时不得读取摘要，该轮按提取失败处理，杜绝旧响应配新参数
                xrc = None
                try:
                    xrc = _CR.run_extraction(name)
                except Exception as e:
                    xrc = 1
                    print("[extract] [warn] %s 提取异常：%r" % (name, e))
            dur_j = time.time() - t_j
            # B02：先判提取返回码再写逐轮 CSV——失败时若磁盘残留旧摘要，
            # 扫描会把旧响应配新轮号写进迭代记录；失败轮只记录提取失败
            if xrc:
                v2_sched.job_end("CZM", name, False, dur_j)
                _att_end("提取失败")
                return {"status": "fail", "reason": "提取失败（returncode=%s，"
                        "summary 未生成本次产物，详见 run\\%s_extract.log）"
                        % (xrc, name), "rnd": rnd}
            summ = _read_summary(name) or {}
            v2_sched.job_end("CZM", name, bool(summ.get("P_peak")), dur_j)
            write_round_csv(mode, base, target, s_last=s, tn_ref=tn_dcb,
                            lefm_cap=lefm_cap, cur_bands=cur_bands_j, expected_gc=gc)
            p = summ.get("P_peak")
            # ★ C01：新算轮次构造真实记录并调用统一评价器——是否越峰、是否
            #   接受、是否收敛、attempt 终态全部以该评价结果为准；删除
            #   "缺位移也当越峰"（旧 dp/df 手工判定）与最终 dev<=tol 旁路。
            new_r = {"rnd": rnd, "sta": state,
                     "meta": meta,
                     "summary": summ, "v1": False,
                     "peak_kill": dict(watch_info) if watch_info.get("triggered")
                     else None}
            e = _EV.evaluate_czm_round(new_r, mode, target, tol=_TOL,
                                       tn_ref=tn_dcb, lefm_cap=lefm_cap,
                                       cur_bands=cur_bands_j, expected_gc=gc)
            cap_rej = _EV.R_CAP_REJECT in e["reasons"]
            if not cap_rej and (e["acceptance"] == _EV.ACC_REJECTED
                                or e["mesh_ok"] is not True
                                or _EV.R_TN_UNVERIFIED in e["reasons"]):
                _att_end("输入或结果待核验/被拒绝", dev=e["dev"],
                         acceptance=e["acceptance"])
                return {"status": "fail", "reason": ";".join(e["reasons"]), "rnd": rnd}
            if state != "completed":
                # —— 规则 8 兜底：求解未完成 → 已强制提取；评价器确认越峰且
                #   未被护栏/依赖拒绝才计入历史（宽判），否则按失败处理
                if e["crossed"] and e["acceptance"] != _EV.ACC_REJECTED:
                    print("[iterate] [warn] 第 %d 轮求解未完成但 P–δ 已越过峰值"
                          "（P=%.4g），该轮计入历史继续迭代" % (rnd, p))
                    _att_end("未完算但越峰，计入历史",
                             dev=e["dev"], acceptance=e["acceptance"])
                    break                        # 视为有效轮次
                _att_end("求解未完成且未越峰/被拒",
                         dev=e["dev"], acceptance=e["acceptance"])
                return {"status": "fail",
                        "reason": "第 %d 轮求解未完成（%s，returncode=%s）且未越峰"
                                  "（P=%s）" % (rnd, state, rc, p)}
            if not p:
                _att_end("无 P_peak")
                return {"status": "fail", "reason": "第 %d 轮提取失败/无 P_peak" % rnd}
            if cap_rej:
                # C01：新算轮 P 超 LEFM 护栏 → 与续算同口径拒绝，不入历史；
                # hist 为空时按初值重跑只会复现 → 直接失败（死循环防线）
                n_cap_rej += 1
                print("[iterate] [warn] 第 %d 轮 P=%.4g 超 LEFM 护栏上限"
                      "（= max(1.02×VCCT 峰值, 1.05×目标 P)），拒绝（伪响应）"
                      % (rnd, p))
                _att_end("P 超 LEFM 护栏，拒绝", dev=e["dev"],
                         acceptance=e["acceptance"])
                if not hist:
                    return {"status": "fail",
                            "reason": "第 %d 轮被 LEFM 伪响应护栏拒绝且无有效历史，"
                                      "按初值重跑只会复现，需人工检查该工况"
                                      "（VCCT 峰值与实测目标 P 是否相容）" % rnd}
                break                            # 换下一轮参数继续
            if not e["crossed"]:
                pass                             # 未越峰 → 进入下方重试分支（统一升强度方向）
            else:
                _att_end("越峰，进入收敛判定", dev=e["dev"],
                         acceptance=e["acceptance"])
                break                            # 已越过峰值，有效轮次
            damaged = (summ.get("n_damaged_nodes") or 0) > 0
            if est_disp is not None:
                # B04：截断窗口不足（未越峰）≠ 强度不合适 → 先恢复原位移
                # disp0、强度不变重试一次，确认原口径下确实未越峰后才进入
                # 原有改强度/放大分支；disp0 全程不回写，原上限不丢失
                trunc = d_disp
                d_disp = disp0
                est_disp = None
                print("[iterate] 第 %d 轮 P–δ 未越过峰值：本轮使用了位移截断"
                      "（δ=%.4g < 原口径 %.4g），先恢复原位移重试（强度 %s=%g 不变）"
                      % (rnd, trunc, disp0, _ITER_KEY[mode], t_next))
                _att_end("恢复原位移重试")
                att_kind, att_parent, att_reason = \
                    "disp_restore", aid, "位移截断未越峰（B04），恢复原口径"
                continue
            if damaged and n_disp < 2:
                new_disp = min(d_disp * _DISP_ESCALATE, _DISP_ESCALATE_CAP)
                if new_disp <= d_disp * (1.0 + 1e-9):
                    _att_end("位移上限无增长", dev=e["dev"], acceptance=e["acceptance"])
                    # A14：位移已达上限且无有效增长，同输入重跑只会复现
                    return {"status": "fail",
                            "reason": "第 %d 轮位移已达上限 %.4g mm 且无有效增长，"
                                      "仍未越峰（有损伤=%s）"
                                      % (rnd, d_disp, damaged)}
                n_disp += 1
                d_disp = new_disp
                print("[iterate] 第 %d 轮 P–δ 未越过峰值（已有损伤 %d 节点），"
                      "位移 ×%g 放大至 δ=%g mm 重跑（不消耗轮次，%d/2）"
                      % (rnd, summ.get("n_damaged_nodes"), _DISP_ESCALATE,
                         d_disp, n_disp))
                _att_end("位移放大重试")
                att_kind, att_parent, att_reason = \
                    "disp_escalate", aid, "损伤未越峰，位移 ×%g" % _DISP_ESCALATE
                continue
            if n_escal >= 2:
                _att_end("强度调整上限内仍无峰")
                return {"status": "fail",
                        "reason": "第 %d 轮 δ 上限内仍无峰（有损伤=%s）" % (rnd, damaged)}
            n_escal += 1
            if damaged:
                # A14：强度兜底同样遵守 ENF 安全上限（旧实现 ×6 可达 900 绕过 cap）
                t_next = min(t_next * 6.0,
                             _TS_CAP if mode == "enf" else 900.0)
                why = "损伤带过宽（%s 过低）→ 提高强度%s" % (
                    _ITER_KEY[mode],
                    "（已达安全上限 %.4g）" % _TS_CAP
                    if mode == "enf" and t_next >= _TS_CAP else "")
            else:
                t_next = max(t_next / 2.0, 0.5)
                why = "全程未起裂（%s 过高）→ 降低强度" % _ITER_KEY[mode]
            d_disp = disp0                       # 恢复原位移口径（不回写 disp0，原上限保留）
            print("[iterate] 第 %d 轮无峰：%s，%s 调整为 %g MPa 重跑本轮"
                  % (rnd, why, _ITER_KEY[mode], t_next))
            _att_end("强度调整重试")
            att_kind, att_parent, att_reason = \
                "strength_change", aid, why

        dev = e["dev"]
        if cap_rej:
            # C01：被护栏拒绝的轮不入历史、不收敛；下一轮按历史重推参数
            if rnd == _MAX_ROUNDS:
                return {"status": "fail",
                        "reason": "达最大轮次 %d；最后轮被 LEFM 护栏拒绝" % rnd}
            rnd += 1
            continue
        hist.append((e["T"], e["P"]))            # 越峰且未被拒绝 → 有效历史点
        print("[iterate] 第 %d 轮结果: P=%.4g (目标 %.4g, 偏差 %.2f%%) | "
              "δ_peak=%.4g | ALLSD/GcA=%s | E_bal=%s | CSDMG@peak=%s | 中段损伤节点=%s"
              % (rnd, p, target, dev * 100, summ.get("delta_peak") or 0,
                 ("%.2f%%" % (summ["ALLSD_over_GcA"] * 100))
                 if summ.get("ALLSD_over_GcA") is not None else "-",
                 ("%.4g" % e["energy_balance"]) if e["energy_balance"] is not None else "-",
                 ("%.4g" % summ["CSDMG_at_peak"])
                 if summ.get("CSDMG_at_peak") is not None else "-",
                 summ.get("n_damaged_mid")
                 if summ.get("n_damaged_mid") is not None else "-"))
        write_round_csv(mode, base, target, s_last=s, tn_ref=tn_dcb,
                        lefm_cap=lefm_cap, cur_bands=cur_bands_j, expected_gc=gc)
        if e["converged"]:
            # C01：收敛结论 = 统一评价器（越峰 + 偏差 ≤ tol + 依赖/护栏 + 网格），
            # 与 read_converged/逐轮 CSV/报表完全同口径；不再用 dev 单条件旁路
            wide = e["acceptance"] == _EV.ACC_WIDE
            print("[iterate] ★ %s 第 %d 轮收敛%s（偏差 %.2f%% ≤ %.0f%%），%s=%g MPa"
                  % (base, rnd, "（宽判）" if wide else "",
                     dev * 100, _TOL * 100, _ITER_KEY[mode], e["T"]))
            _STORE.log_event("case_converged", case["spec"],
                             {"mode": mode, "rnd": rnd, "T": float(e["T"]),
                              "dev": dev, "wide": wide,
                              "acceptance": e["acceptance"]})
            return {"status": "converged", "T": float(e["T"]), "rnd": rnd,
                    "dev": dev, "P": float(e["P"]),
                    "acceptance": e["acceptance"]}
        if rnd == _MAX_ROUNDS:
            return {"status": "fail",
                    "reason": "达最大轮次 %d 仍未收敛（当前偏差 %.2f%%）"
                              % (rnd, dev * 100)}
        # ★ Gc 能量自洽反演：越峰但 |偏差| > tol → 按实测缩放律 P∝√Gc 单变量
        #   校正 Gc，强度保持不变（gc_hold）。一步逼近目标，残差由下一轮复评。
        if _GC_INV and n_gc_inv < _GC_INV_MAX and abs(dev) > _TOL:
            f_raw = (target / p) ** 2
            f = min(max(f_raw, 1.0 / 3.0), 3.0)
            gc_new = min(max(gc * f, _GC_MIN), _GC_MAX)
            if abs(gc_new / gc - 1.0) > 0.02:
                n_gc_inv += 1
                print("[iterate] [gc-inv] 第 %d 轮 dev=%+.2f%% > tol → "
                      "Gc 能量反演（P∝√Gc 实测缩放律）: Gc %.6g ×%.4f → "
                      "%.6g N/mm（%s=%g 保持不变，第 %d/%d 次校正）"
                      % (rnd, dev * 100, gc, f, gc_new, _ITER_KEY[mode],
                         e["T"], n_gc_inv, _GC_INV_MAX))
                gc = gc_new
                gc_hold = e["T"]
                _gc_inv_note = ("Gc 能量反演 ×%.3f（P∝√Gc，%s 保持不变）"
                                % (f, _ITER_KEY[mode]))
        rnd += 1
    return {"status": "fail", "reason": "轮次耗尽"}


def _read_summary(name):
    p = _summary_path(name)
    if not os.path.isfile(p):
        return None
    with open(p, "rb") as f:
        return _load_json(f.read())


# ---------------------------------------------------------------------------
# ★ 判定门（仅预警不阻断；两个判定点见 _tn_gate/_ceiling_gate）
# ---------------------------------------------------------------------------
_TN_RANGE = (1.0, 200.0)   # Tn 经验合理区间（MPa），超界提示核对 DCB 标定
_TN_D0DF_WARN = 0.5        # δ0/δf 警戒比（V1 教训：>0.95 本构不可行 → ENF 必死）
_CEILING_K = 233.5         # ENF LEFM 平台 P_ceiling ≈ k·√Gc（V4 实测标定：
                           #   D-Cu-DRY 渐近 173.51 = k·√0.5521，300μm+μ0.1 口径）
                           #   ★【占位】旧体系标定值，新体系（LC1/LC2）臂刚度/胶层
                           #   量级不同，需用新体系 VCCT 峰值重标定后更新；判定门
                           #   仅预警不阻断（RUN_CEILING_GATE=off 可关闭）
_CEILING_GATE = "warn"     # warn=仅预警 | off=关闭（run_some 经 configure 注入）


def _tn_gate(sib_case, tn, card=None):
    """★ 判定门 1（CZM-DCB 算完后、Tn 代入 ENF 前）：Tn 合理性 + δ0/δf 本构可行性。

    δ0/δf = Tn²/(2·GcI·Kn)：>0.95 起裂即 snap（V1 实测"ENF 必死"区），
    >0.5 预警软化段偏短。仅打印预警，不阻断迭代（可人工复核后继续）。
    card：ENF 工况材料卡路径——interface_stiffness 依赖 builder 当前卡，
    调用点在 _ensure_card 之前时必须传入（修复：kn=None 崩溃）。
    """
    import v2_vcct
    try:
        vgc = v2_vcct.read_summary(sib_case["vcct_job"]).get("Gc")
    except Exception:
        vgc = None
    kn = None
    try:
        if card is not None:
            with v2_sched.gen_lock():
                _ensure_card(card, sib_case)   # interface_stiffness 依赖当前材料卡
        kn = _CB.interface_stiffness(t_ad=sib_case.get("t_ad"))[0]  # 4b：按案例界面层厚
    except Exception:
        kn = None                          # 判定门是建议性检查，失败不阻断
    if vgc and vgc > 0 and kn:
        r = float(tn) * float(tn) / (2.0 * float(vgc) * kn)
        if r > 0.95:
            print("[gate] ★ 本构不可行预警 %s：Tn=%g → δ0/δf=%.2f > 0.95"
                  "（起裂即 snap，ENF 预期无法收敛，建议复核 Tn/GcI）"
                  % (sib_case["spec"], tn, r))
        elif r > _TN_D0DF_WARN:
            print("[gate] 警戒 %s：Tn=%g → δ0/δf=%.2f > %.2f（软化段偏短，"
                  "ENF 收敛可能偏难）" % (sib_case["spec"], tn, r, _TN_D0DF_WARN))
        else:
            print("[gate] 本构可行性 %s：δ0/δf=%.2f（≤%.2f，正常）"
                  % (sib_case["spec"], r, _TN_D0DF_WARN))
    if not (_TN_RANGE[0] <= float(tn) <= _TN_RANGE[1]):
        print("[gate] 提示 %s：Tn=%g 超出经验区间 %s，请核对 DCB 标定"
              % (sib_case["spec"], tn, _TN_RANGE))


def _ceiling_gate(case, gc, lefm_cap=None):
    """★ 判定门 2（ENF 起算前）：天花板预算——目标 P vs LEFM 平台估算。

    P_ceiling ≈ _CEILING_K·√Gc（k 由 V4 实测标定，随臂刚度/口径有偏差，
    作筛选用）。目标/P_ceiling ≥1.0 → LEFM 平台不够，迭代预期只到宽判；
    0.93~1.0 → 贴顶；<0.93 → 有望正式收敛。仅预警，不阻断。
    """
    if _CEILING_GATE == "off":
        return
    if not gc or gc <= 0:
        return
    target = float(case["target_P"])
    p_ceil = _CEILING_K * (float(gc) ** 0.5)
    ratio = target / p_ceil
    if ratio >= 1.0:
        tag = "★ 不可达预警：目标 P ≥ LEFM 平台估算 → 预期只能宽判/无法收敛"
    elif ratio >= 0.93:
        tag = "贴顶预警：目标已用掉平台 %.0f%%" % (ratio * 100.0)
    else:
        tag = "正常（余量 %.0f%%）" % ((1.0 - ratio) * 100.0)
    print("[gate] 天花板预算 %s：目标 %.4g vs P_ceiling≈%.4g（%.1f·√Gc=%.4f）→ %s"
          % (case["spec"], target, p_ceil, _CEILING_K, float(gc), tag))


# ---------------------------------------------------------------------------
# 单工况入口（DCB / ENF 通吃）
# ---------------------------------------------------------------------------
def _read_tn_dcb(sib_case):
    """读同组 DCB 工况收敛的 Tn（无收敛轮次返回 None）。

    A04：仅接受网格与当前分段表一致的 V2 收敛轮（旧网格/缺信息的轮次
    不再作为 ENF 的 Tn 依赖来源）。
    """
    bands = v2_cases.get_case_x_bands(sib_case)
    cur_bands = [list(b) for b in bands] if bands else None
    if _DX:
        cur_bands = None
    import v2_vcct
    vs = v2_vcct.read_summary(sib_case["vcct_job"])
    if not v2_vcct.usable(vs):
        return None
    got = read_converged(sib_case["czm_base"], "dcb", sib_case["target_P"],
                         cur_bands=cur_bands,
                         expected_gc=(None if _GC_INV else vs["Gc"]))
    if got:
        return got[0]
    return None


def run_case(case, stacks, mat_dir, dcb_of):
    """单工况：解析材料卡 → 取 VCCT Gc（ENF 另取 DCB 的 Tn 与 LEFM 上限）→ 迭代。"""
    import v2_vcct
    mode = "dcb" if case["load_type"] == "DCB" else "enf"
    from v2_cases import card_path
    card = card_path(case, mat_dir)          # 新链路按 cases.mat_card；旧链路 8 卡
    # Gc：取自同工况 VCCT 摘要——A06：复用 v2_vcct.usable（有限正数 + 满载
    # 明确），不再只查 Gc 真值（负/NaN/未达满载的 Gc 不进入 CZM 标定）
    vs = v2_vcct.read_summary(case["vcct_job"])
    if not v2_vcct.usable(vs):
        raise RuntimeError("VCCT 结果缺失/无效（%s），无法提供 Gc"
                           % case["vcct_job"])
    gc = float(vs["Gc"])
    tn_dcb = lefm_cap = None
    if mode == "enf":
        sib = dcb_of.get((case["ad_type"], case["interface"], case["moisture"]))
        if sib is None:
            raise RuntimeError("无同组 DCB 工况可提供 Tn（%s）" % case["spec"])
        tn_dcb = _read_tn_dcb(sib)
        if tn_dcb is None:
            raise RuntimeError("同组 DCB（%s）尚未收敛出 Tn，先跑 DCB" % sib["spec"])
        print("[iterate] ENF 法向强度 = 同组 DCB 收敛值：Tn=%g MPa" % tn_dcb)
        _tn_gate(sib, tn_dcb, card)          # ★ 判定门 1：DCB 算完后先判定再代入
        lefm_cap = vs.get("peak_abs_P")      # LEFM 稳态上限（伪响应护栏）
        _ceiling_gate(case, gc, lefm_cap)    # ★ 判定门 2：天花板预算（ENF 起算前）
    # C07：生成前任务保护——存在旧求解 .lck 但无批次锁时，说明可能有活跃
    # 外部任务，拒绝生成 INP/meta（不等 runner 清理时才发现）
    v2_sched.check_activity_evidence(_OUT_ROOT, case["czm_base"])
    # A01：跨进程工况锁——锁内才允许扫描轮次/生成 INP/meta/清理/提交，
    # 第二个批次对同工况拒绝提交（CaseBusy），不覆盖活跃轮次产物
    with v2_sched.case_lock(_OUT_ROOT, case["czm_base"]):
        _STORE.log_event("case_start", case["spec"],
                         {"mode": mode, "target_P": float(case["target_P"])})
        return _iterate(case, card, mode, gc, case["target_P"], stacks,
                        tn_dcb=tn_dcb, lefm_cap=lefm_cap)


def _fire_report(case):
    """工况收敛/失败后单工况回填汇总（update_case 只扫该工况，报告由 CSV 重建）。"""
    if _REPORT_HOOK is None:
        return
    with _REPORT_LOCK:
        try:
            _REPORT_HOOK(case)
        except Exception as e:
            print("[report] [warn] 回填汇总失败：%r" % e)


def fire_report(case):
    """公开刷新入口（批次三）：VCCT 完成等事件也触发单工况回填（未配置钩子时 no-op）。"""
    _fire_report(case)


def run_case_checked(case, stacks, mat_dir, record_fail, dcb_of):
    """单工况包装：run_case → 打印 PASS/FAIL → 失败记录（线程安全）。"""
    mode = "dcb" if case["load_type"] == "DCB" else "enf"
    print("=" * 70)
    print("[czm] %s（%s 迭代，目标 P=%.4g N/mm，δ=%.4g mm）"
          % (case["spec"], mode.upper(), case["target_P"],
             case.get("target_disp") or 0.0))
    try:
        res = run_case(case, stacks, mat_dir, dcb_of)
    except Exception as e:
        res = {"status": "fail", "reason": "异常 %r" % e}
        traceback.print_exc()
    if res["status"] in ("converged", "skip"):
        v2_sched.case_converged()          # 工况级收敛计数（区别于轮次）
        print("[czm] [pass] %s：%s=%g MPa（第 %s 轮，偏差 %.2f%%）"
              % (case["spec"], _ITER_KEY[mode], res["T"],
                 res.get("rnd", "-"), (res.get("dev") or 0.0) * 100))
        _fire_report(case)                 # 收敛 → 单工况回填汇总
    else:
        _STORE.end_open_attempts(case["spec"], res.get("reason", "工况失败"))
        print("[czm] [fail] %s：%s" % (case["spec"], res.get("reason")))
        record_fail(case["spec"], "CZM-" + mode.upper(), res.get("reason", "未知"))
        _fire_report(case)                 # 失败也回填（failed.csv 已更新）
    return res


# ---------------------------------------------------------------------------
# 阶段入口
# ---------------------------------------------------------------------------
def run_stage(cases, stacks, mat_dir, record_fail, all_cases=None):
    """stage: czm 单独运行：DCB 阶段（并行迭 Tn）→ ENF 阶段（并行迭 Ts）。

    ENF 的 Tn 回填仅在同组 DCB 阶段结束后可用，故两阶段串行推进，阶段内并行。
    all_cases：全量工况（未按试算名单过滤）——ENF 的同组 DCB（dcb_of）必须
    在全量里找，否则名单只含 ENF/部分 DCB 时会误报"无同组 DCB 可提供 Tn"
    （试算名单 3 工况即触发此问题；同组 DCB 未在名单内时其 Tn
    由 read_converged 从 V1 收敛轮次读取）。
    """
    dcb_of = {}
    for c in (all_cases or cases):
        if c["load_type"] == "DCB":
            dcb_of[(c["ad_type"], c["interface"], c["moisture"])] = c
    v2_sched.set_total("CZM", len(cases))
    n_ok = n_fail = 0
    for label, grp in (("DCB（迭代 Tn，Ts=Tt 锁死 1e3）",
                        [c for c in cases if c["load_type"] == "DCB"]),
                       ("ENF（回填同组 DCB 的 Tn，迭代 Ts=Tt）",
                        [c for c in cases if c["load_type"] == "ENF"])):
        if not grp:
            continue
        print("=" * 70)
        print("[czm] 阶段 %s：%d 个工况并行（作业槽 %d × %d 核，与 VCCT 共享槽位）"
              % (label, len(grp), v2_sched.slots(), _CPUS))
        with ThreadPoolExecutor(max_workers=min(len(grp), _MAX_THREADS)) as pool:
            futs = [pool.submit(run_case_checked, c, stacks, mat_dir,
                                record_fail, dcb_of) for c in grp]
            for fut in futs:
                res = fut.result()
                if res["status"] in ("converged", "skip"):
                    n_ok += 1
                else:
                    n_fail += 1
    print("=" * 70)
    print("[czm] 批次结束：成功 %d / 失败 %d（失败已记录 failed.csv，重跑自动续算）"
          % (n_ok, n_fail))
    return 0 if n_fail == 0 else 1
