# -*- coding: utf-8 -*-
r"""V2 整合版 · VCCT 层：按工况（测试抽取结果每行）运行 VCCT 流水（并行）。

复用 VCCT 构建器/运行器/提取器（vcct_builder / vcct_run / vcct_report，源码已整体
位于本目录 VCCT\ 子目录，经 sys.path 引入，自包含）。每个工况
（= 一个测试文件行，DCB/ENF 单一工况）：

  规范命名 spec（如 AD_A-CU-DCB-DRY）→ 作业名 VCCT-<spec>
  卡   = 0_MAT\MAT_AD_<X>_<Dry|Wet>.inp（缺卡 → 跳过并记录）
  叠层 = 基础信息表 AD-PI / AD-CU 分表（按湿度取 DRY/WET 列）注入 cfg
  加载 = 力控制，P = 该工况三试件峰值均值（DCB 向上拉 +P；ENF 节点加载下压 -P，
         不建辊轴 —— 现行 ENF 节点加载模式）
  输出 = <OUT_ROOT>\VCCT\<作业名>\{<作业名>.inp, meta.json, run\...}
  Gc   = run\<作业名>_extract_summary.json 的 "Gc"（峰值帧沿绑定前沿 max；
         DCB → GcI 供 CZM DCB 迭代；ENF → GcII 供 CZM ENF 迭代）

并发（v2_sched）：
  · 构建 INP / 换材料卡在 gen_lock 临界区内串行（builder 为模块级单例）；
  · 求解+提取在 job_slot 内执行，与 CZM 共用作业槽池 → VCCT/CZM 并行不空转。

跳过规则：run\<作业名>_extract_summary.json 已存在（含有效 Gc）→ 跳过该工况
（后续增加测试数据重跑时自动续算未完成工况）。
结果可用判据：Gc 有效且达到满载（reached_full_load 非 False）；求解未完成但
摘要有效时同样视为可用并记录（流水线规则 8）。

打印风格对齐 VCCT_CanShu（[generate]/[run]/[extract]/[report]/[skip]/[fail]）。
"""

import json
import os
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

import v2_sched

# 由 configure() 注入（未注入即报错，无兜底路径）
_VB = None                 # vcct_builder 模块
_VR = None                 # vcct_run 模块
_REPORT = None             # vcct_report 模块
_OUT_ROOT = None           # <OUT_ROOT>\VCCT
_DX = None
_RELAX_LEN = None
_OUTPUT_EVERY = None
_EXE = None
_CPUS = 4
_MEMORY = "4 gb"
_PARALLEL = 2
_STAGGER = 5.0
_CUR_CARD = None           # 当前已注入构建器的材料卡（换卡才重置材料缓存）
_EXTERNAL = ()             # 外部只读摘要根（历史结果归档）——Gc 沿用历史值时从此读取
_MAX_THREADS = 16          # 工况级线程上限（线程大部分时间在等作业槽）
_REPORT_HOOK = None        # 工况终态回填汇总的回调（C03：独立 VCCT 与链式共用入口）
_REPORT_LOCK = threading.Lock()

_BASE_MODEL = {"DCB": "D-Cu-DCB-Dry-VCCT", "ENF": "D-Cu-ENF-Dry-VCCT"}


def configure(vcct_code_dir, out_root, dx=None, relax_len=None,
              output_every=None, exe=None, cpus=4, memory="4 gb",
              parallel=2, stagger=5.0, external_roots=(), report_hook=None):
    r"""注入路径/资源（主控入口在 import 后调用一次）。

    external_roots：外部只读摘要根（历史结果归档）。
    决策：全部从头算 → 默认不注入（隔离开关 run_v2.RUN_USE_V1_HISTORY=False）；
    若注入则 read_summary 先查本根再查外部根（沿用 V1 的 Gc）。
    """
    global _VB, _VR, _REPORT, _OUT_ROOT, _DX, _RELAX_LEN, _OUTPUT_EVERY
    global _EXE, _CPUS, _MEMORY, _PARALLEL, _STAGGER, _CUR_CARD, _EXTERNAL
    global _REPORT_HOOK
    if vcct_code_dir not in sys.path:
        sys.path.insert(0, vcct_code_dir)
    import vcct_builder
    import vcct_run
    import vcct_report
    _VB, _VR, _REPORT = vcct_builder, vcct_run, vcct_report
    _OUT_ROOT = out_root
    _DX = dx
    _RELAX_LEN = relax_len
    _OUTPUT_EVERY = output_every
    _EXE = exe
    _CPUS = int(cpus)
    _MEMORY = memory
    _PARALLEL = int(parallel)
    _STAGGER = float(stagger)
    os.makedirs(out_root, exist_ok=True)
    _EXTERNAL = tuple(r for r in (external_roots or ()) if r)
    _REPORT_HOOK = report_hook
    _CUR_CARD = None
    _VB.configure(project_root=None, model_root=_OUT_ROOT,
                  example_dir=None, mat_card=None)
    _VR.configure(out_root=_OUT_ROOT, cpus=_CPUS, memory=_MEMORY,
                  double=True, exe=_EXE, parallel=_PARALLEL, stagger=_STAGGER)


def _ensure_card(card, case=None):
    """★ 必须在 v2_sched.gen_lock() 内调用：换材料卡（含材料缓存失效）。

    ★ 4b：case（新链路工况 dict）带 materials（案例叠层材料名集合）时，
    同步参数化构建器 REQUIRED_MATERIALS（AL/CFRP_PLY/SI 等）——名单与卡
    一起切换，缓存键含名单防止错配。
    """
    global _CUR_CARD
    req = tuple((case or {}).get("materials") or ())
    key = (card, req)
    if _CUR_CARD == key:
        return
    _VB._MATERIALS = None                 # 材料卡缓存失效
    if req:
        _VB.set_required_materials(req)
    _VB.configure(project_root=None, model_root=_OUT_ROOT,
                  example_dir=None, mat_card=card)
    _CUR_CARD = key


# ---------------------------------------------------------------------------
# 摘要读取 / 可用性判据
# ---------------------------------------------------------------------------
def summary_path(job):
    """摘要路径：先本根（V2），再外部只读根（V1，结果沿用时的 Gc 来源）。"""
    for root in (_OUT_ROOT,) + _EXTERNAL:
        p = os.path.join(root, job, "run", job + "_extract_summary.json")
        if os.path.isfile(p):
            return p
    return os.path.join(_OUT_ROOT, job, "run", job + "_extract_summary.json")


def read_summary(job):
    p = summary_path(job)
    if not os.path.isfile(p):
        return None
    with open(p, "rb") as f:
        data = f.read()
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return json.loads(data.decode(enc))
        except (UnicodeDecodeError, ValueError):
            continue
    return None


def usable(summ):
    """结果可用判据（A06）：Gc 为有限正数 且 满载标志明确为 True。

    与旧口径的差异：
    · 负数/NaN/inf 不再因 Python 真值被接受（isfinite + >0）；
    · 缺失 reached_full_load 字段视为"待核验"→ 不可用（旧口径当 True）；
      旧结果缺字段会显式失败而不是悄悄放行。
    """
    if not summ:
        return False
    g = summ.get("Gc")
    if not isinstance(g, (int, float)) or isinstance(g, bool):
        return False
    import math
    if not math.isfinite(g) or g <= 0:
        return False
    return summ.get("reached_full_load") is True


# ---------------------------------------------------------------------------
# 单工况全流程（build → submit → extract → 摘要）
# ---------------------------------------------------------------------------
def _make_cfg(job, case, stacks):
    """工况 → VCCT 模型配置（基准几何模板 + 工况命名/叠层/实测力）。

    ★ 4b：几何/叠层/分段表经 apply_case_model 注入——新链路按案例
    specimen_config 现算，旧链路（selftest/param_study）走原 apply_stack 口径。
    必须在 gen_lock 内调用（内部读材料卡缓存）。
    """
    from v2_cases import apply_case_model
    overrides = {"_dx_override": _DX, "_relax_len": _RELAX_LEN,
                 "output_every_n": _OUTPUT_EVERY}
    if case["load_type"] == "ENF":
        overrides["_roller"] = False         # ★ ENF 节点加载模式（不建辊轴）
    cfg = _VB.make_model_config(_BASE_MODEL[case["load_type"]], **overrides)
    apply_case_model(cfg, case, stacks)      # 新旧双路径（几何/叠层/X 分段表）
    cfg["name"] = job
    cfg["bc"]["control"] = "force"
    cfg["bc"]["force"] = case["target_P"] if case["load_type"] == "DCB" \
        else -case["target_P"]               # ENF 压头向下（负=下压）
    cfg["P_meas"] = case["target_P"]
    return cfg


def run_case(case, card, stacks):
    """单工况全流程。返回 {"status": ok|skip|fail, "Gc", ...}。"""
    job = case["vcct_job"]                   # VCCT-<spec>（spec 已含 DCB/ENF）
    old = read_summary(job)
    if usable(old):
        print("[skip] %s：摘要已存在且有效（Gc=%.6g），跳过" % (job, old["Gc"]))
        import v2_report_store as _S0
        _S0.log_event("case_skip", case["spec"],
                      {"Gc": float(old["Gc"]), "Gc_source": old.get("Gc_source")})
        return {"status": "skip", "Gc": float(old["Gc"]),
                "Gc_source": old.get("Gc_source", ""),
                "peak_abs_P": old.get("peak_abs_P"), "summary": old}
    # C07：生成前任务保护——存在旧求解 .lck 但无批次锁时拒绝生成/覆盖输入
    v2_sched.check_activity_evidence(_OUT_ROOT, job)
    # A01：跨进程工况锁——锁内才允许生成 INP/meta / 清理 / 提交，第二个批次
    # 对同工况拒绝提交（CaseBusy），不覆盖活跃产物、不终止对方进程
    with v2_sched.case_lock(_OUT_ROOT, job):
        return _run_case_locked(case, card, stacks, job)


def _run_case_locked(case, card, stacks, job):
    # —— 构建（临界区，串行）
    with v2_sched.gen_lock():
        _ensure_card(card, case)
        cfg = _make_cfg(job, case, stacks)
        inp, meta = _VB.build_and_write(cfg)
    print("[generate] %s | %s控制 P=%s | 单元 %d | dx=%.4g | a0=%.2f"
          % (os.path.basename(inp), meta.get("control"), meta.get("force"),
             meta["n_elements"], meta["dx"], meta.get("a0", -1)))
    import v2_report_store as _STORE
    try:
        from v2_czm import _meta_fp as _mfp
        fp = _mfp(meta, card)
    except Exception:
        fp = ""
    import v2_result_eval as _EV
    aid = _STORE.begin_attempt(case["spec"], "VCCT", kind="formal",
                               params={"Gc": meta.get("gc"),
                                       "disp": meta.get("disp")},
                               job_dir=os.path.join(_OUT_ROOT, job),
                               fp=fp, policy=_EV.POLICY_VERSION)
    # —— 求解 + 提取（占用作业槽，与 CZM 共享）
    with _STORE.attempt_guard(aid), v2_sched.job_slot():
        v2_sched.job_begin("VCCT", job)
        t0 = time.time()
        rc, _jd = _VR.run_job(job)
        state = _VR.check_sta(job)[0]
        if state != "completed":
            print("[run] [warn] %s 求解未完成（%s，returncode=%s）→ 按规则 8 仍尝试提取"
                  % (job, state, rc))
        ext_err = None
        xrc = None
        try:
            xrc = _VR.run_extraction(job)
        except FileNotFoundError as e:
            ext_err = "无 ODB（%s）" % e
            print("[extract] [fail] %s：%s" % (job, e))
        except Exception as e:
            ext_err = "提取异常: %r" % e
            print("[extract] [fail] %s：提取异常 %r" % (job, e))
        if xrc:                               # A02：接收提取返回码（异常之外的失败）
            ext_err = "提取失败（returncode=%s，summary 未生成本次产物）" % xrc
            print("[extract] [fail] %s：%s" % (job, ext_err))
        dur = time.time() - t0
    if ext_err:
        v2_sched.job_end("VCCT", job, False, dur)
        _STORE.end_attempt(aid, result={"solve_rc": rc, "sta": state,
                                        "extract_rc": xrc},
                           next_action="提取失败",
                           job_dir=os.path.join(_OUT_ROOT, job))
        return {"status": "fail", "reason": ext_err}
    summ = read_summary(job)
    v2_sched.job_end("VCCT", job, usable(summ), dur)
    _STORE.end_attempt(aid, result={"solve_rc": rc, "sta": state,
                                    "extract_rc": xrc, "P_peak":
                                        summ.get("peak_abs_P"),
                                    "Gc": summ.get("Gc")},
                       next_action=("Gc 有效" if usable(summ) else "结果不可用"),
                       job_dir=os.path.join(_OUT_ROOT, job))
    if not usable(summ):
        why = "无摘要" if not summ else \
            ("未达满载（peak=%.4g / P_apply=%.4g）"
             % (summ.get("peak_abs_P") or 0.0, abs(meta.get("force") or 0.0)))
        return {"status": "fail", "reason": "结果不可用（%s）" % why}
    return {"status": "done", "Gc": float(summ["Gc"]),
            "Gc_source": summ.get("Gc_source", ""),
            "peak_abs_P": summ.get("peak_abs_P"),
            "monotonic": summ.get("monotonic"),
            "reached": summ.get("reached_full_load"),
            "state": state}


def run_case_checked(case, stacks, mat_dir, record_fail):
    """单工况包装：解析材料卡 → run_case → 打印 PASS/FAIL → 失败记录（线程安全）。

    C03：独立 vcct 阶段与链式流水线共用同一事件刷新入口——每工况终态
    （done/skip/fail）均触发 report_hook 回填，不等全部工况结束。
    """
    print("=" * 70)
    print("[vcct] %s（%s，目标 P=%.4g N/mm，力控加载 | 位移参数仅针对 CZM，来源 %s）"
          % (case["spec"], case["load_type"], case["target_P"], case["src_file"]))
    import v2_report_store as _S0
    _S0.log_event("case_start", case["spec"],
                  {"load_type": case["load_type"],
                   "target_P": float(case["target_P"])})
    try:
        from v2_cases import card_path
        card = card_path(case, mat_dir)      # 新链路按 cases.mat_card；旧链路 8 卡
        res = run_case(case, card, stacks)
    except Exception as e:
        res = {"status": "fail", "reason": "异常 %r" % e}
        traceback.print_exc()
    if res["status"] in ("done", "skip"):
        print("[vcct] [pass] %s：Gc=%.6g（来源 %s，峰值 P=%.4g）"
              % (case["spec"], res["Gc"], res.get("Gc_source", "-"),
                 res.get("peak_abs_P") or 0.0))
        _fire_report(case)
    else:
        _S0.end_open_attempts(case["spec"], res.get("reason", "工况失败"))
        print("[vcct] [fail] %s：%s" % (case["spec"], res.get("reason")))
        record_fail(case["spec"], "VCCT", res.get("reason", "未知"))
        _S0.log_event("case_fail", case["spec"],
                      {"reason": res.get("reason", "未知")})
        _fire_report(case)
    return res


def _fire_report(case):
    """C03：工况终态回填汇总（独立 VCCT 与链式路径共用同一刷新入口）。"""
    if _REPORT_HOOK is None:
        return
    with _REPORT_LOCK:
        try:
            _REPORT_HOOK(case)
        except Exception as e:
            print("[report] [warn] VCCT 终态回填汇总失败：%r" % e)


def run_stage(cases, stacks, mat_dir, record_fail):
    """stage: vcct（单独运行）：全部工况并行，作业槽数 = RUN_PARALLEL。"""
    v2_sched.set_total("VCCT", len(cases))
    print("[vcct] %d 个工况并行（作业槽 %d × %d 核/作业，与 CZM 共享槽位）"
          % (len(cases), v2_sched.slots(), _CPUS))
    results = {}
    if cases:
        with ThreadPoolExecutor(max_workers=min(len(cases), _MAX_THREADS)) as pool:
            futs = [(c["spec"], pool.submit(run_case_checked, c, stacks,
                                            mat_dir, record_fail))
                    for c in cases]
            for spec, fut in futs:
                results[spec] = fut.result()
    n_ok = sum(1 for r in results.values() if r["status"] in ("done", "skip"))
    n_fail = len(results) - n_ok
    print("=" * 70)
    print("[vcct] 批次结束：成功 %d / 失败 %d（失败已记录 failed.csv，重跑自动续算）"
          % (n_ok, n_fail))
    report_summary()
    return 0 if n_fail == 0 else 1


def report_summary():
    """VCCT 汇总报告（Gc_summary.csv + report/）；供 vcct 阶段与流水线复用。"""
    if _REPORT is None or not getattr(_VB, "MODEL_ROOT", None):
        return
    try:
        _REPORT.main(model_root=_VB.MODEL_ROOT, cases={})
    except Exception as e:
        print("[report] [warn] VCCT 汇总报告生成失败：%r" % e)
