# -*- coding: utf-8 -*-
r"""V2 整合版 · 并发调度：全局作业槽 + 构建器临界区。

两级并发控制（VCCT 与 CZM 共用，二者自然并行）：

· job_slot（作业槽，数量 = RUN_PARALLEL）
    Abaqus 求解/提取进程的实际并发上限。只在"提交求解 → 提取完成"期间持有，
    持有期间占用 RUN_CPUS 个 CPU 核。VCCT 与 CZM 抢同一池槽位：
    槽位空出来就给下一个待跑的作业（可能是另一工况的 VCCT，也可能是 CZM 某轮），
    因此 VCCT 与 CZM 计算真正并行、互不空转。

· gen_lock（构建器临界区）
    vcct_builder / czm_v3_builder 是模块级单例（材料卡路径、材料缓存均为全局变量），
    make_*_config + apply_stack + build_and_write + 换卡 必须串行执行；单次仅几十毫秒，
    不占用作业槽，对总时长无影响。

用法（run_v1.py）：
    import v2_sched
    v2_sched.set_slots(RUN_PARALLEL)
    with v2_sched.gen_lock():   ... 构建 INP ...
    with v2_sched.job_slot():   ... 提交求解 + 提取 ...
"""

import contextlib
import glob
import json
import os
import threading
import time


@contextlib.contextmanager
def file_mutex(path, timeout=30.0):
    """由操作系统释放的跨进程互斥；锁文件保留，避免删除/重建的竞态。"""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "a+b") as f:
        f.seek(0, 2)
        if f.tell() == 0:
            f.write(b"0")
            f.flush()
        deadline = time.monotonic() + timeout
        while True:
            try:
                f.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise CaseBusy("互斥锁占用：%s" % path)
                time.sleep(.05)
        try:
            yield
        finally:
            f.seek(0)
            if os.name == "nt":
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

_GEN = threading.Lock()
_SLOTS = threading.Semaphore(2)
_N = 2


# ---------------------------------------------------------------------------
# 跨进程工况锁（A01）：同一工况的构建/清理/提交/提取在批次之间互斥。
#   背景：进程槽/线程锁只对本 Python 进程有效；第二个批次启动会对同名工况
#   覆盖 INP/meta、删除活跃作业产物、重复提交求解。现以 O_EXCL 锁文件判定
#   归属：锁中记录 pid/启动时间，pid 存活 → 拒绝提交（CaseBusy）；pid 已退出
#   → 接管失效锁（记录日志）。绝不自动终止外部进程。
# ---------------------------------------------------------------------------
class CaseBusy(RuntimeError):
    """工况已被其他批次进程占用（拒绝重复提交；不终止对方）。"""


# C07：进程内锁登记——键 = 规范化(root+job)（不同 root 的同名 job 不混用），
# 每键独立 threading.RLock（同线程可重入、异线程互斥）+ owner/嵌套计数。
_HELD_LOCKS = {}           # key -> {"path","lock","owner","count"}
_HELD_GUARD = threading.Lock()


def _lock_key(root, job):
    return os.path.normcase(os.path.abspath(os.path.join(root or "", job or "")))


def _pid_alive(pid):
    """判断锁归属 pid 是否存活；判定失败时保守视为存活（宁可拒绝，不可误杀）。

    C07：Windows OpenProcess 失败须区分错误码——权限不足（ACCESS_DENIED 等）
    说明进程存在 → 存活；仅"参数无效（进程不存在）"才判死亡。
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return True
    if pid <= 0:
        return True
    if pid == os.getpid():
        return True
    if os.name == "nt":
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if h:
                k32.CloseHandle(h)
                return True
            err = k32.GetLastError()
            # 87/1168=ERROR_INVALID_PARAMETER 等 → 进程不存在；5=ACCESS_DENIED、
            # 其他未知错误 → 保守按存活处理
            return err not in (87, 1168)
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _case_lock_path(root, job):
    return os.path.join(root, job, ".batchlock_%s.lock" % job)


def _acquire_case_lock(path, job):
    """获取跨进程锁文件（O_EXCL）；已有锁按 pid 归属判定：存活 → CaseBusy，失效 → 接管。

    C07：接管前重读锁文件确认归属未变（防止"检查的是 A、删除的已是 B"的
    并发失效锁竞争）；归属已变则回到重试循环重新判定。
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = json.dumps({"pid": os.getpid(), "job": job,
                          "started": time.strftime("%Y-%m-%d %H:%M:%S")},
                         ensure_ascii=False)
    for _attempt in range(3):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, payload.encode("utf-8"))
            finally:
                os.close(fd)
            return
        except FileExistsError:
            pass
        except OSError as e:
            raise CaseBusy("工况锁创建失败（%s）：%r" % (path, e))
        # 已有锁文件：读取归属并判定
        info, pid = {}, None
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                info = json.load(f)
            pid = info.get("pid")
        except Exception:
            pass                      # 读不出归属 → 保守按存活处理
        if _pid_alive(pid):
            raise CaseBusy(
                "工况 %s 已被其他批次占用（锁 %s，pid=%s，启动于 %s）——拒绝重复提交，"
                "请先确认已有批次结束；本程序不会自动终止外部进程"
                % (job, path, pid, (info or {}).get("started", "?")))
        # 失效锁接管：删除前确认仍是所检查的锁（pid 未变）
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                cur = json.load(f)
            if cur.get("pid") != pid:
                continue              # 归属已变 → 重新走判定循环
        except Exception:
            pass
        try:
            os.remove(path)
            print("[lock] 检测到失效工况锁（pid=%s 已退出），已接管：%s" % (pid, path))
        except OSError as e:
            raise CaseBusy("工况 %s 存在失效锁但无法移除（%s）：%r" % (job, path, e))
    raise CaseBusy("工况锁多次获取失败：%s" % path)


@contextlib.contextmanager
def case_lock(root, job):
    """跨进程工况锁上下文：锁内才允许生成 INP/meta、清理旧产物、提交求解。

    C07：进程内同线程可重入（嵌套计数），其他线程在 RLock 上排队等待——
    不能同时进入同 job 临界区；锁键 = 规范化 root+job，不同 root 互不冒用。
    """
    path = _case_lock_path(root, job)
    key = _lock_key(root, job)
    with _HELD_GUARD:
        h = _HELD_LOCKS.get(key)
        if h is None:
            h = {"path": path, "lock": threading.RLock(),
                 "owner": None, "count": 0}
            _HELD_LOCKS[key] = h
    h["lock"].acquire()                   # 同线程重入 / 异线程阻塞
    acquired = False
    try:
        with _HELD_GUARD:
            new_generation = h["count"] == 0
            h["owner"] = threading.get_ident()
            h["count"] += 1
        if new_generation:
            with file_mutex(path + ".guard"):
                _acquire_case_lock(path, job)
            acquired = True
            # 父进程退出不代表求解器结束，取得所有权后仍必须检查。
            check_activity_evidence(root, job)
        yield
    finally:
        with _HELD_GUARD:
            h["count"] -= 1
            innermost = h["count"] == 0
            if innermost:
                h["owner"] = None
        if innermost and acquired:
            try:
                with file_mutex(path + ".guard"):
                    with open(path, encoding="utf-8") as f:
                        owned = json.load(f).get("pid") == os.getpid()
                    if owned:
                        os.remove(path)
            except (OSError, ValueError):
                print("[lock] [warn] 工况锁释放失败（请手动清理）：%s" % path)
        h["lock"].release()


# ---------------------------------------------------------------------------
# C07：生成前任务保护（旧批次/外部活动任务的输入不受影响）
#   .lck 始终作为独立活动证据；父批次退出不代表求解器退出。
# ---------------------------------------------------------------------------
def _find_solver_lck(root, job):
    """查找 job（含其轮次/子目录）的求解器 .lck 证据；返回首个命中路径或 None。"""
    hits = []
    direct = os.path.join(root, job)
    if os.path.isdir(direct):
        hits += glob.glob(os.path.join(direct, "**", "*.lck"), recursive=True)
    if os.path.isdir(root):
        hits += glob.glob(os.path.join(root, (job or "") + "-R*", "run",
                                       "*.lck"))
    return hits[0] if hits else None


def check_activity_evidence(root, job):
    """生成前检查：任何求解 .lck 均拒绝，批次锁不能豁免。"""
    lck = _find_solver_lck(root, job)
    if lck:
        raise CaseBusy(
            "检测到疑似活跃任务的求解锁 %s——拒绝生成/覆盖输入；"
            "请人工确认该任务状态后处理（本程序不会自动终止任何进程）" % lck)


def set_slots(n):
    """设置作业槽数量（= 同时运行的 Abaqus 进程数）。"""
    global _SLOTS, _N
    _N = max(1, int(n))
    _SLOTS = threading.Semaphore(_N)
    return _N


def slots():
    return _N


@contextlib.contextmanager
def gen_lock():
    """构建器临界区：同一时刻只允许一个线程构建 INP / 切换材料卡。"""
    with _GEN:
        yield


@contextlib.contextmanager
def job_slot():
    """作业槽：同一时刻最多 N 个 Abaqus 求解/提取进程。"""
    _SLOTS.acquire()
    try:
        yield
    finally:
        _SLOTS.release()


# ---------------------------------------------------------------------------
# 进度统计（打印风格对齐 VCCT_CanShu 的"[run] 完成 ... 用时 x min"）
# ---------------------------------------------------------------------------
_T0 = time.time()
_STAT = {"VCCT": {"ok": 0, "fail": 0, "case_ok": 0, "total": None},
         "CZM": {"ok": 0, "fail": 0, "case_ok": 0, "total": None}}
_STAT_LOCK = threading.Lock()


def reset_progress():
    """批次开始时调用：清零计数、重置总时长起点。"""
    global _T0
    with _STAT_LOCK:
        _T0 = time.time()
        for st in _STAT.values():
            st.update(ok=0, fail=0, case_ok=0, total=None)


def set_total(stage, total):
    with _STAT_LOCK:
        _STAT[stage]["total"] = int(total)


def case_converged(stage="CZM"):
    """工况级收敛 +1（CZM：一条工况链收敛/已收敛时调用，区别于轮次计数）。"""
    with _STAT_LOCK:
        _STAT[stage]["case_ok"] += 1


def _hms(sec):
    sec = int(round(sec))
    return "%02d:%02d:%02d" % (sec // 3600, sec % 3600 // 60, sec % 60)


def _stat_str(stage):
    with _STAT_LOCK:
        st = dict(_STAT[stage])
    total = st["total"]
    if stage == "CZM":
        # 双口径：轮次无分母（多轮迭代会远超工况数），工况级收敛才有 /24
        return ("CZM 轮次 %d · 已收敛 %d/%s · 失败 %d"
                % (st["ok"], st["case_ok"], total if total else "?", st["fail"]))
    done = ("%d/%d" % (st["ok"], total)) if total else "%d" % st["ok"]
    return "%s 已完成 %s · 失败 %d" % (stage, done, st["fail"])


def job_begin(stage, job):
    """模型提交后打印一行进度（在 job_slot 内调用）。"""
    with _STAT_LOCK:
        el = time.time() - _T0
    print("[progress] 提交 %-42s | %s | 总时长 %s"
          % (job, _stat_str(stage), _hms(el)))


def job_end(stage, job, ok, dur):
    """模型计算+提取完成后打印一行进度并更新计数。"""
    with _STAT_LOCK:
        _STAT[stage]["ok" if ok else "fail"] += 1
        el = time.time() - _T0
    print("[progress] %s %-42s | 本作业用时 %8s | %s | 总时长 %s"
          % ("完成" if ok else "失败", job, _hms(dur),
             _stat_str(stage), _hms(el)))


# ---------------------------------------------------------------------------
# 文件写入防占用 + 原子发布（A11）
#   1) 先写同目录临时文件 → os.replace 原子替换：中断/崩溃只留完整旧快照，
#      不再出现半截 CSV/MD；
#   2) PermissionError（Excel 占用）时重试，仍失败明确返回 False 并打印
#      "未发布"——调用方据此检查，不再出现"打印成功但磁盘没更新"。
# ---------------------------------------------------------------------------
def safe_write(path, writer, label=None, retries=2, wait=1.0):
    """原子写文件：writer(target) 接收本次实际写入的目标路径（先临时后替换）。

    返回 True=已发布；False=被占用未发布（旧文件保持原样，下次写入/重跑补齐）。
    """
    name = label or (os.path.basename(path) if path else str(writer))
    tmp = "%s.tmp%d" % (path, os.getpid())
    for attempt in range(retries + 1):
        try:
            writer(tmp)                       # 实际写临时文件
            os.replace(tmp, path)             # 原子发布（Windows 同卷原子）
            return True
        except PermissionError as e:
            if attempt < retries:
                time.sleep(wait)
                continue
            try:
                if os.path.isfile(tmp):
                    os.remove(tmp)            # 清理残留临时文件
            except OSError:
                pass
            print("[warn] %s 未发布：文件被占用（Excel 打开中？），保留上份快照"
                  "（计算结果不受影响，下次写入/重跑自动补齐）：%s" % (name, e))
            return False
        except Exception:
            try:
                if os.path.isfile(tmp):
                    os.remove(tmp)            # 写入中途异常也清理，不留半文件
            except OSError:
                pass
            raise
