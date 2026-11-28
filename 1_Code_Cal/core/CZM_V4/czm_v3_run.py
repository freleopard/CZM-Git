# -*- coding: utf-8 -*-
"""CZM_V3 作业提交与监控（datacheck / interactive 求解 / ODB 提取 / 状态检查）。

路径与求解资源全部由主控脚本 run_czm_v3.py 在 import 后调用 configure() 注入
（本文件不写死任何路径：结果根目录、Abaqus 可执行文件均须注入，缺失即报错）。
"""

import json
import os
import shutil
import subprocess
import sys
import threading
import time

_DONE_MARK = "THE ANALYSIS HAS COMPLETED SUCCESSFULLY"

# 模块级全局（configure 注入；不写死任何路径/求解器，未注入即报错）
OUT_ROOT = None
_EXE = None
_CPUS = 4
_MEMORY = "90%"
_DOUBLE = True
# 并发控制：最多 _PARALLEL 个 Abaqus 进程（求解/提取各占 1 槽），
# 相邻两次提交至少间隔 _STAGGER 秒（防止同时提交时 .lck/许可冲突）
_PARALLEL = 1
_STAGGER = 0.0
_SEM = None
_SEM_LOCK = threading.Lock()
_SUBMIT_LOCK = threading.Lock()
_LAST_SUBMIT = [0.0]
# ★ peak watch（越峰即杀）配置：enabled=False 退化为现行为（算完整加载窗）
_PW = {"enabled": False, "drop": 0.01, "min_frac": 0.30,
       "poll_sec": 60.0, "n_confirm": 3}


def configure(out_root=None, cpus=None, memory=None, double=None, exe=None,
              parallel=None, stagger=None, peak_watch=None, peak_drop=None,
              peak_min=None, peak_poll=None, peak_confirm=None):
    """由主控脚本注入路径与求解资源参数（在 import 后调用一次）。

    peak_watch：True=求解中启动 .dat 越峰监控，确认真峰已过即终止求解器；
    peak_drop/min/poll/confirm：判峰下降比例、P_max 启动门限（×目标P）、
    .dat 轮询间隔（秒）、连续下降增量数。缺省沿用现有 _PW 值。
    """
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
    if peak_watch is not None:
        _PW["enabled"] = bool(peak_watch)
    if peak_drop is not None:
        _PW["drop"] = float(peak_drop)
    if peak_min is not None:
        _PW["min_frac"] = float(peak_min)
    if peak_poll is not None:
        _PW["poll_sec"] = float(peak_poll)
    if peak_confirm is not None:
        _PW["n_confirm"] = int(peak_confirm)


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
    if not OUT_ROOT:
        raise RuntimeError("OUT_ROOT 未配置：请在 run_czm_v3.py 调 czm_v3_run.configure(out_root=...)")
    return os.path.join(OUT_ROOT, model_name)


def _job_dir(model_name):
    return os.path.join(_model_dir(model_name), "run")


def abaqus_exe():
    """Abaqus 可执行文件：只使用 run_czm_v3.py 预设区 RUN_ABAQUS_EXE 注入的固定版本命令。"""
    if _EXE:
        return _EXE
    raise FileNotFoundError(
        "Abaqus 可执行文件未配置：请在 run_czm_v3.py 预设区 RUN_ABAQUS_EXE 中指定绝对路径"
        "（如 D:\\SIMULIA\\Commands\\abq2023.bat）。")


_JOB_EXTS = (".lck", ".dat", ".msg", ".sta", ".odb", ".log", ".prt", ".com", ".sim",
             ".odb_f", ".pcs", ".pmf", ".abq", ".pac", ".res", ".sel", ".stt", ".mdl")


def _clean_old(jd, job):
    """删除 run 目录中该 job 的旧产物（代替交互式覆盖确认）。

    A01：删除前先检查 .lck——存在即视为可能有活跃求解进程，拒绝清理与重复
    提交（抛 RuntimeError），不再把 .lck 当作可删残留；删除失败（文件被占用）
    同样抛错，禁止"伪装成干净重跑"覆盖活跃产物。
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


def _start_peak_watch(model_name, job, watch_info):
    """按 meta.json 的 peak_watch spec 启动 .dat 监控线程。

    返回 PeakWatcher 或 None（meta 无 spec/缺目标P → 不监控，照旧求解）。
    目标 P 从 watch_info["target_p"] 读取（调用方 v2_czm 注入）。
    """
    try:
        import czm_peak_watch
    except ImportError as e:
        print("[peak-watch] [warn] %s 监控模块不可用，退化为完整求解：%r"
              % (model_name, e))
        return None
    meta_path = os.path.join(_model_dir(model_name), "meta.json")
    spec = None
    try:
        with open(meta_path, "rb") as f:
            spec = (json.loads(f.read().decode("utf-8-sig")) or {}).get("peak_watch")
    except Exception:
        spec = None
    target = None
    if isinstance(watch_info, dict):
        target = watch_info.get("target_p")
    if not spec or not spec.get("p") or not target:
        print("[peak-watch] %s：无 spec（旧 inp）或缺目标 P → 跳过监控" % model_name)
        return None
    return czm_peak_watch.PeakWatcher(
        _job_dir(model_name), job, target, spec,
        drop=_PW["drop"], min_frac=_PW["min_frac"],
        poll_sec=_PW["poll_sec"], n_confirm=_PW["n_confirm"]).start()


def _write_peak_json(jd, job, info):
    """越峰即杀详情落盘（迭代记录/评价追溯用，评价器不读此文件）。"""
    try:
        with open(os.path.join(jd, job + "_peak_watch.json"), "w",
                  encoding="utf-8") as f:
            json.dump(info, f, ensure_ascii=False, indent=2)
    except OSError as e:
        print("[peak-watch] [warn] peak_kill 详情写盘失败：%r" % e)


def _wait_with_watch(proc, watcher):
    """等待求解进程；监控确认越峰 → taskkill /F /T 杀整棵进程树。

    返回 (rc, triggered)。shell=True 下 proc.pid 为 cmd.exe（父壳），
    /T 连杀子进程树（abaqus.bat → standard.exe）；杀后属主已死，
    .lck 为残留 → 就地删除（A01 只拦"非我提交"的 .lck，此处是我们
    自己刚杀掉的作业）。
    """
    while True:
        try:
            return proc.wait(timeout=5.0), False
        except subprocess.TimeoutExpired:
            info = watcher.result()
            if not info.get("triggered"):
                continue
            print("[peak-watch] 确认越峰（P_max=%.4g，杀时 P=%.4g，δ=%.4g，"
                  "%d 帧连续下降 ≥%g）→ 终止求解器（taskkill /F /T /PID %s）"
                  % (info.get("p_max") or 0.0, info.get("p_kill") or 0.0,
                     info.get("delta_kill") or 0.0, info.get("n_frames") or 0,
                     1 - _PW["drop"], proc.pid))
            subprocess.call("taskkill /F /T /PID %d" % proc.pid, shell=True,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
            try:
                rc = proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                rc = proc.wait()
            # .lck 与 job 同名（watcher._dat 即 <jd>/<job>.dat）
            lck = os.path.splitext(watcher._dat)[0] + ".lck"
            try:
                os.remove(lck)
                print("[peak-watch] 已清除残留 .lck：%s" % os.path.basename(lck))
            except OSError:
                pass                     # 删不掉由提取侧副本方案兜底
            return rc, True


def run_job(model_name, datacheck=False, wait=True, extra=None,
            watch=None, watch_info=None):
    """提交作业。datacheck 用独立 job 名 <model>_DC，避免覆盖求解产物。

    watch：None=按模块配置（RUN_PEAK_WATCH）；False=禁用（探针等需要
    完整 P–δ 曲线的作业必须显式传 False）；True=强制启用。
    watch_info：dict，触发越峰杀时回填监控详情（p_max/p_kill/delta_kill…）。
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
    cmd.append("double=both" if _DOUBLE else "single")
    cmd.append("cpus=%d" % _CPUS)
    cmd.append("memory=%s" % _MEMORY)
    if wait:
        cmd.append("interactive")
    if extra:
        cmd += list(extra)

    watch_on = (not datacheck) and (_PW["enabled"] if watch is None else bool(watch))
    tag = "datacheck" if datacheck else "solve"
    log_path = os.path.join(jd, "%s_%s.log" % (job, tag))
    print("[solve] solver: %s" % abaqus_exe())
    # 实参可见性：并发排查时直接看每作业实际下发的核数/内存/双精度
    print("[solve] %s %s（日志: %s）| cpus=%d memory=%s double=%s%s"
          % (tag, model_name, os.path.basename(log_path), _CPUS, _MEMORY,
             "both" if _DOUBLE else "single",
             " | peak-watch=on" if watch_on else ""))
    print("[solve] cmd: %s" % subprocess.list2cmdline(cmd))
    sem = _slot()
    sem.acquire()
    watcher = None
    triggered = False
    try:
        _throttle()
        with open(log_path, "w") as logf:
            if watch_on:
                proc = subprocess.Popen(cmd, cwd=jd, shell=True, stdout=logf,
                                        stderr=subprocess.STDOUT)
                watcher = _start_peak_watch(model_name, job, watch_info)
                if watcher is None:
                    rc = proc.wait()
                else:
                    rc, triggered = _wait_with_watch(proc, watcher)
            else:
                rc = subprocess.call(cmd, cwd=jd, shell=True, stdout=logf,
                                     stderr=subprocess.STDOUT)
        if watcher is not None:
            watcher.stop()
            watcher.join(5.0)
            if triggered and isinstance(watch_info, dict):
                watch_info.update(watcher.result())
                _write_peak_json(jd, job, watcher.result())
        state, _sta = check_sta(model_name if not datacheck else job)
        print("[solve] %s 完成（returncode=%s，.sta: %s%s）"
              % (model_name, rc, state if not datacheck else "-",
                 "，peak_kill" if triggered else ""))
    finally:
        sem.release()
    return rc, jd


def check_sta(model_name):
    """读取 .sta 判断作业状态：completed / aborted / running_or_incomplete / not_found。"""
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
    """删除旧提取产物（A02/B02）：摘要/CSV。

    同轮重跑/改参重跑若不先删旧摘要，本次提取失败时上层会读到旧 P_peak，
    造成"旧响应与新参数配对"的错误收敛。先清空 → 新鲜性检测退化为
    "本次是否生成"，杜绝旧结果兜底。
    B02：删除失败（旧摘要被占用等）必须抛错阻止本次提取成功判定——旧实现
    吞掉 OSError 后"文件存在"会被误当成"本次生成"。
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
    B02 验收分支：清理失败（旧摘要删不掉）、命令返回 0 但未生成、摘要为
    旧文件（mtime 早于清理时刻）、损坏/空摘要——均不接受，返回非 0。
    """
    jd = _job_dir(model_name)
    odb_path = odb_path or os.path.join(jd, model_name + ".odb")
    if not os.path.isfile(odb_path):
        raise FileNotFoundError("ODB 不存在：%s" % odb_path)
    # peak kill 后 .lck 残留 + ODB 可能仍带独占锁（已知问题，副本提取方案
    # 已多次验证有效）：有 .lck 时改用副本提取，原 ODB 不受影响。
    odb_copy = None
    if os.path.isfile(os.path.join(jd, model_name + ".lck")):
        odb_copy = os.path.join(jd, model_name + "_pwcopy.odb")
        print("[extract] 检测到 .lck 残留（peak kill？）→ 副本提取 %s"
              % os.path.basename(odb_copy))
        shutil.copyfile(odb_path, odb_copy)
        odb_path = odb_copy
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
    script = os.path.join(here, "czm_v3_extract_odb.py")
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
    if odb_copy:
        try:
            os.remove(odb_copy)
        except OSError:
            pass                     # 删不掉不影响结果（下次 _clean_old 兜底）
    if rc or not fresh or parsed is None:
        print("[extract] 失败（returncode=%s，本次有效摘要=%s），详见 %s"
              % (rc, "有" if parsed is not None else "无",
                 os.path.basename(log_path)))
        return rc or 1
    print("[extract] %s：P=%.6g，Gc=%.6g，δ_peak=%.4g"
          % (model_name, parsed.get("P_peak") or 0.0, parsed.get("Gc") or 0.0,
             parsed.get("delta_peak") or 0.0))
    return 0


if __name__ == "__main__":
    print("abaqus:", _EXE or "(未配置：run_czm_v3.py 预设区 RUN_ABAQUS_EXE)")
    print("out_root:", OUT_ROOT or "(未配置：run_czm_v3.py 调 configure(out_root=...))")
