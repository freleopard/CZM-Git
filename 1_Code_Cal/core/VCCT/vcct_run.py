# -*- coding: utf-8 -*-
"""VCCT 作业提交与监控（datacheck / interactive 求解 / 状态检查）。

路径与求解资源参数全部由主控脚本 run_vcct.py 顶部预设区在 import 后调用
configure() 注入（本文件不写死任何路径；未注入即报错）。
并行设置：并发槽信号量 + 提交节流。
"""

import json
import os
import subprocess
import sys
import threading
import time

_DONE_MARK = "THE ANALYSIS HAS COMPLETED SUCCESSFULLY"
_FAIL_MARK = "ABAQUS JOB"           # .sta 中以 "ABAQUS JOB xxx ABORTED" 结尾

# 模块级全局（configure 注入；不设任何兜底路径，未注入即报错）
OUT_ROOT = None             # 结果根目录（run_vcct.py 路径预设区注入）
_EXE = None                 # Abaqus 可执行文件（run_vcct.py 的 RUN_ABAQUS_EXE 注入）
_CPUS = 4
_MEMORY = "90%"
_DOUBLE = True
# 并发控制（参照 czm_run.py）：最多 _PARALLEL 个 Abaqus 进程（求解/提取各占 1 槽），
# 相邻两次提交至少间隔 _STAGGER 秒（防止同时提交时 .lck/许可冲突）
_PARALLEL = 1
_STAGGER = 0.0
_SEM = None
_SEM_LOCK = threading.Lock()
_SUBMIT_LOCK = threading.Lock()
_LAST_SUBMIT = [0.0]


def configure(out_root=None, cpus=None, memory=None, double=None, exe=None,
              parallel=None, stagger=None):
    """由主控脚本 run_vcct.py 注入路径与求解资源参数（在 import 后调用一次）。"""
    global OUT_ROOT, _EXE, _CPUS, _MEMORY, _DOUBLE, _PARALLEL, _STAGGER, _SEM
    if out_root:
        OUT_ROOT = out_root
    if exe is not None:
        _EXE = exe
    if cpus:
        _CPUS = int(cpus)
    if memory:
        _MEMORY = memory
    if double is not None:
        _DOUBLE = bool(double)
    if parallel:
        with _SEM_LOCK:
            _PARALLEL = int(parallel)
            _SEM = None                     # 下次取槽时按新并发数重建
    if stagger is not None:
        _STAGGER = float(stagger)


def _slot():
    """并发槽信号量（惰性创建；求解与 ODB 提取共用，防止超开 Abaqus 进程）。"""
    global _SEM
    if _SEM is None:
        with _SEM_LOCK:
            if _SEM is None:
                _SEM = threading.BoundedSemaphore(max(1, _PARALLEL))
    return _SEM


def _throttle():
    """提交节流：相邻提交至少间隔 _STAGGER 秒（多线程同时提交时排队放行）。"""
    if _STAGGER <= 0:
        return
    with _SUBMIT_LOCK:
        now = time.time()
        wait = _LAST_SUBMIT[0] + _STAGGER - now
        if wait > 0:
            time.sleep(wait)
        _LAST_SUBMIT[0] = time.time()


def _model_dir(model_name):
    return os.path.join(OUT_ROOT, model_name)


def _job_dir(model_name):
    return os.path.join(OUT_ROOT, model_name, "run")


def abaqus_exe():
    """Abaqus 可执行文件（统一由 run_vcct.py 预设区 RUN_ABAQUS_EXE 指定）。"""
    if _EXE:
        return _EXE
    raise FileNotFoundError(
        "Abaqus 可执行文件未配置：请在 run_vcct.py 顶部预设区 RUN_ABAQUS_EXE 指定"
        "（路径统一在 run_vcct.py 维护）。")


_JOB_EXTS = (".lck", ".dat", ".msg", ".sta", ".odb", ".log", ".prt", ".com", ".sim",
             ".odb_f", ".pcs", ".pmf", ".abq", ".pac", ".res", ".sel", ".stt", ".mdl")


def _clean_old(jd, job):
    """删除 run 目录中该 job 的旧产物（代替 Abaqus 交互式覆盖确认，analysis
    不支持 askdelete=NO）。datacheck 与求解因此必须用不同 job 名。

    A01：.lck 存在视为可能有活跃求解进程，拒绝清理与重复提交；删除失败
    （文件被占用）抛错，禁止"伪装成干净重跑"覆盖活跃产物。
    """
    lck = os.path.join(jd, job + ".lck")
    if os.path.isfile(lck):
        raise RuntimeError(
            "检测到同名作业 .lck（%s）——可能存在活跃求解进程，拒绝清理与重复提交；"
            "请人工确认作业状态后处理" % lck)
    removed, failed = [], []
    for fn in os.listdir(jd):
        base, ext = os.path.splitext(fn)
        if base == job and ext.lower() in _JOB_EXTS:
            try:
                os.remove(os.path.join(jd, fn))
                removed.append(fn)
            except OSError as e:
                failed.append((fn, e))
    if removed:
        print("[run] 已清理旧产物: %s" % ", ".join(sorted(removed)))
    if failed:
        raise RuntimeError("旧产物清理失败 %d 个（文件被占用？），拒绝提交：%s"
                           % (len(failed),
                              ", ".join("%s(%r)" % (fn, e) for fn, e in failed)))


def run_job(model_name, datacheck=False, wait=True, extra=None):
    """提交作业。

    datacheck=True 仅做最小程度运行（数据检查，不求解），用于验证 INP 有效性。
    datacheck 使用独立 job 名 <model>_DC，避免覆盖求解产物（.sta / .odb）。
    返回 (returncode, job_dir)。
    """
    inp = os.path.join(_model_dir(model_name), model_name + ".inp")
    if not os.path.isfile(inp):
        raise FileNotFoundError("INP 不存在：%s（先运行 generate）" % inp)
    jd = _job_dir(model_name)
    if not os.path.isdir(jd):
        os.makedirs(jd)

    job = model_name + ("_DC" if datacheck else "")
    _clean_old(jd, job)

    cmd = [abaqus_exe(), "job=%s" % job, "input=%s" % inp]
    if datacheck:
        cmd.append("datacheck")
    # 并行核数 / 内存 / 精度：由 run_vcct.py 顶部"运行预设区"经 configure() 注入
    cmd.append("double=both" if _DOUBLE else "single")
    cmd.append("cpus=%d" % _CPUS)
    cmd.append("memory=%s" % _MEMORY)
    if wait:
        cmd.append("interactive")
    if extra:
        cmd += list(extra)

    # 求解器输出写入日志文件，终端只打印简短进度行（参照 RVE 主控风格）
    tag = "datacheck" if datacheck else "solve"
    log_path = os.path.join(jd, "%s_%s.log" % (job, tag))
    print("[solve] solver: %s" % abaqus_exe())
    print("[solve] %s %s（日志: %s）" % (tag, model_name, os.path.basename(log_path)))
    sem = _slot()
    sem.acquire()
    try:
        _throttle()
        with open(log_path, "w") as logf:
            rc = subprocess.call(cmd, cwd=jd, shell=True, stdout=logf,
                                 stderr=subprocess.STDOUT)
        state, _sta = check_sta(model_name if not datacheck else job)
        print("[solve] %s 完成（returncode=%s，.sta: %s）"
              % (model_name, rc, state if not datacheck else "-"))
    finally:
        sem.release()
    return rc, jd


def check_sta(model_name):
    """读取 .sta 判断作业状态：completed / aborted / running / not_found。"""
    sta = os.path.join(_job_dir(model_name), model_name + ".sta")
    if not os.path.isfile(sta):
        return "not_found", sta
    with open(sta, "r", encoding="utf-8", errors="replace") as f:
        txt = f.read()
    if _DONE_MARK in txt:
        return "completed", sta
    if "ABORTED" in txt or "ANALYSIS HAS NOT BEEN COMPLETED" in txt:
        return "aborted", sta
    return "running_or_incomplete", sta


def _clean_old_extract(prefix):
    """删除旧提取产物（A02/B02，同 czm_v3_run）：先清空再提取，杜绝旧摘要兜底。

    B02：删除失败必须抛错阻止本次提取成功判定（旧实现吞 OSError 后
    "文件存在"会被误当成"本次生成"）。
    """
    removed, failed = [], []
    jd = os.path.dirname(prefix) or "."
    stem = os.path.basename(prefix)
    try:
        names = os.listdir(jd)
    except OSError as e:
        raise RuntimeError("提取产物目录不可读（%s）：%r" % (jd, e))
    for fn in names:
        if fn.startswith(stem) and (fn.endswith(".csv") or fn.endswith(".json")):
            try:
                os.remove(os.path.join(jd, fn))
                removed.append(fn)
            except OSError as e:
                failed.append((fn, e))
    if failed:
        raise RuntimeError("旧提取产物清理失败 %d 个（文件被占用？），"
                           "本次提取拒绝执行：%s"
                           % (len(failed),
                              ", ".join("%s(%r)" % (fn, e) for fn, e in failed)))
    return removed


def run_extraction(model_name, odb_path=None, tag=None):
    """调 abaqus python 运行 ODB 提取脚本，输出 CSV/JSON 到 run 目录。

    返回 0=提取成功且 summary 为本次新生成、可解析；非 0=失败（调用方必须
    检查返回值，失败时不得读取本次摘要——A02/B02）。
    B02 验收分支：清理失败、返回 0 但未生成、旧摘要（mtime 早于清理时刻）、
    损坏/空摘要——均不接受，返回非 0。
    """
    jd = _job_dir(model_name)
    odb_path = odb_path or os.path.join(jd, model_name + ".odb")
    if not os.path.isfile(odb_path):
        raise FileNotFoundError("ODB 不存在：%s" % odb_path)
    meta_path = os.path.join(_model_dir(model_name), "meta.json")
    prefix = os.path.join(jd, (model_name if tag is None else tag) + "_extract")
    summary = prefix + "_summary.json"
    removed = _clean_old_extract(prefix)     # 清理失败 → RuntimeError，直接中断
    if removed:
        print("[extract] 已清除旧提取产物 %d 个（防旧摘要兜底）" % len(removed))
    if os.path.isfile(summary):
        raise RuntimeError("旧提取摘要清理后仍存在（%s），拒绝本次提取" % summary)
    t0 = time.time()                          # 新鲜度基准 = 清理完成时刻
    here = os.path.dirname(os.path.abspath(__file__))
    script = os.path.join(here, "vcct_extract_odb.py")
    cmd = [abaqus_exe(), "python", script, odb_path, meta_path, prefix]
    log_path = os.path.join(jd, "%s_extract.log" % model_name)
    print("[extract] %s（日志: %s）" % (os.path.basename(odb_path), os.path.basename(log_path)))
    # abaqus python 在脚本抛异常时仍可能返回 0，故以"本次新生成 + 可解析"为准
    sem = _slot()
    sem.acquire()
    try:
        _throttle()
        with open(log_path, "w") as logf:
            rc = subprocess.call(cmd, cwd=jd, shell=True, stdout=logf,
                                 stderr=subprocess.STDOUT)
        fresh = False
        if os.path.isfile(summary):
            try:
                fresh = os.path.getmtime(summary) >= t0 - 1e-3
            except OSError:
                fresh = False
        parsed = None
        if fresh:
            try:
                with open(summary, "r", encoding="utf-8") as f:
                    parsed = json.load(f)
                if not isinstance(parsed, dict):
                    parsed = None
            except (ValueError, OSError):
                parsed = None
    finally:
        sem.release()
    if rc or not fresh or parsed is None:
        print("[extract] 失败（returncode=%s，本次有效摘要=%s），详见 %s"
              % (rc, "有" if parsed is not None else "无",
                 os.path.basename(log_path)))
        return rc or 1
    print("[extract] %s：Gc=%.6g（来源 %s），峰值P=%.6g，δ=%.4g"
          % (model_name, parsed.get("Gc") or 0.0, parsed.get("Gc_source") or "-",
             parsed.get("peak_abs_P") or 0.0, parsed.get("delta_final") or 0.0))
    return 0


if __name__ == "__main__":
    print("abaqus:", abaqus_exe())
    print("out_root:", OUT_ROOT)
