# -*- coding: utf-8 -*-
r"""V2 记录层：attempt 明细 + 事件流 + 失败补写（重规划方案 §4.3 / C05 持久化）。

定位：批次的 append-only 记录，供报告层聚合，不参与任何判定。
  · 每批次一个 run_id（目录 <OUT_ROOT>\report\记录\<run_id>\）——C05：run_id
    带唯一后缀（pid+计数），同秒两次启动不冲突；
  · 尝试明细 尝试.csv：每次求解提交一行——C05：begin_attempt 即持久化完整
    输入（提交前落盘 + attempt_started 事件），end_attempt 保存完整响应/
    评价/真实耗时/求解目录；CSV 写失败不得先 pop 丢记录，保留补写队列；
  · 事件流 事件.jsonl：append-only，attempt_end 事件携带完整行（可重建）；
  · 写入经跨进程写锁（O_EXCL 锁文件 + 超时）保护：CSV 读改写原子发布；
  · configure_readonly：独立 report 只读打开历史记录（不创建求解批次、
    不新建目录）。

未 configure()（如报表单独运行）时所有接口为 no-op，不影响原有流程。
"""

import contextlib
import csv
import json
import os
import re
import sys
import threading
import time
import uuid
import hashlib

import v2_sched

_CFG = {"root": None, "run_id": None, "enabled": False}
_GUARD = threading.Lock()
_ATTEMPTS = {}                                # attempt_id -> row dict（未终态）
_PENDING = {}                                 # attempt_id -> row dict（落盘失败待补写）
_ATTEMPT_SEQ = {}
_RUN_SEQ = {"n": 0}
_PKEYS = [("Tn", "Tn_MPa"), ("Ts", "Ts_MPa"), ("Tt", "Tt_MPa"),
          ("Gc", "Gc_Nmm"), ("disp", "disp_mm")]

TRY_COLS = ["run_id", "attempt_id", "时间", "规范命名", "阶段", "类型",
            "轮次", "父attempt", "重试原因",
            "Tn_MPa", "Ts_MPa", "Tt_MPa", "Gc_Nmm", "disp_mm",
            "求解rc", "sta状态", "提取rc",
            "P_peak", "delta_peak", "delta_final", "越峰",
            "偏差", "接受状态", "下一动作", "耗时_s", "输出目录",
            # C05 版本化追加（仅尾部新列，下游按列名读取不受影响）：
            "开始时间", "结束时间", "求解目录", "输入指纹", "策略版本"]
EVENT_TYPES = ("batch_start", "case_start", "case_skip", "case_converged",
               "case_wide_converged", "case_fail", "case_candidate",
               "attempt_started", "attempt_end", "escalate", "strength_change",
               "fail_csv_pending", "batch_end")
_POLICY_VER = ""


def configure(out_root):
    """设置记录根 <OUT_ROOT>\report\记录 并初始化存储目录（计算批次入口）。"""
    root = os.path.join(out_root, "report", "记录")
    os.makedirs(root, exist_ok=True)
    if _CFG.get("root") != root:
        with _GUARD:
            _ATTEMPTS.clear()
            _PENDING.clear()
        _CFG["run_id"] = None
    _CFG.update(root=root, enabled=True)


def configure_readonly(out_root):
    """独立 report 只读入口：仅定位记录根供读取，不创建目录/批次（C04）。"""
    root = os.path.join(out_root, "report", "记录")
    if os.path.isdir(root):
        _CFG.update(root=root, enabled=True)
        _CFG.pop("run_id", None)
        _CFG["run_id"] = None
    else:
        _CFG.update(root=None, run_id=None, enabled=False)


def new_run(label="", meta=None):
    """开新批次：返回 run_id（也写入 记录\最新run.txt 供报告定位）。

    C05：run_id = RUN-<秒级时间>-<pid%10000>-<进程内计数>，同秒两次启动
    不复用目录；批次清单.json 记录 scope/输入与策略版本（meta 注入）。
    """
    if not _CFG["enabled"]:
        return None
    with _GUARD:
        _RUN_SEQ["n"] += 1
        n = _RUN_SEQ["n"]
    run_id = "RUN-%s-%04d-%03d-%s" % (time.strftime("%Y%m%d-%H%M%S"),
                                   os.getpid() % 10000, n, uuid.uuid4().hex)
    d = os.path.join(_CFG["root"], run_id)
    try:
        os.makedirs(d)
    except OSError as e:
        print("[record] [error] 批次记录目录创建失败：%r（记录层不可用，"
              "计算继续但无持久化）" % e)
        return None
    _CFG["run_id"] = run_id
    manifest = {"run_id": run_id, "label": label,
                "start": time.strftime("%Y-%m-%d %H:%M:%S"),
                "policy": "v2-final-v2",
                "pid": os.getpid()}
    if isinstance(meta, dict):
        manifest.update(meta)
    with open(os.path.join(d, "批次清单.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    v2_sched.safe_write(os.path.join(_CFG["root"], "最新run.txt"),
                        lambda t: open(t, "w", encoding="utf-8").write(run_id))
    log_event("batch_start", "", {"run_id": run_id, "label": label,
                                  "meta": meta or {}})
    print("[record] 批次记录开启：%s" % run_id)
    return run_id


def current_run():
    return _CFG.get("run_id") if _CFG["enabled"] else None


def _run_dir(run_id=None):
    if not _CFG["enabled"]:
        return None
    rid = run_id or _CFG.get("run_id")
    if not rid:
        return None
    return os.path.join(_CFG["root"], rid)


# ---------------------------------------------------------------------------
# 跨进程记录写锁（C05：单一写入者；超时视为占用失败 → 进入补写队列）
# ---------------------------------------------------------------------------
class _WriteBusy(Exception):
    pass


@contextlib.contextmanager
def _record_write_lock(path, timeout=5.0):
    try:
        with v2_sched.file_mutex(path + ".mutex", timeout=timeout):
            legacy = path + ".wlock"
            if os.path.isfile(legacy):
                try:
                    with open(legacy, encoding="utf-8") as f:
                        pid = json.load(f).get("pid")
                    if not v2_sched._pid_alive(pid):
                        os.remove(legacy)
                except (OSError, ValueError):
                    pass  # 未知持有者，保持保守拒绝
            with _legacy_write_lock(path, timeout):
                yield
    except v2_sched.CaseBusy as e:
        raise _WriteBusy(str(e))


@contextlib.contextmanager
def _legacy_write_lock(path, timeout=5.0):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lpath = path + ".wlock"
    deadline = time.time() + timeout
    fd = None
    while True:
        try:
            fd = os.open(lpath, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            if time.time() >= deadline:
                raise _WriteBusy("记录写锁被占用：%s" % lpath)
            time.sleep(0.1)
        except OSError as e:
            raise _WriteBusy("记录写锁创建失败：%r" % e)
    try:
        os.write(fd, json.dumps({"pid": os.getpid(),
                                 "t": time.strftime("%H:%M:%S")}).encode())
    finally:
        os.close(fd)
    try:
        yield
    finally:
        try:
            os.remove(lpath)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# attempt 明细（C05：begin 即持久化；end 失败进补写队列；CSV 为派生视图）
# ---------------------------------------------------------------------------
def begin_attempt(spec, stage, kind="formal", rnd=None, params=None,
                  parent=None, reason="", job_dir=None, fp=None,
                  policy=None, disp_orig=None, disp_est=None):
    """登记一次求解尝试并**立即持久化**，返回 attempt_id（未启用返回 None）。

    kind：formal（正式）/ probe（探针）/ disp_restore（B04 恢复原位移）/
          disp_escalate（位移放大）/ strength_change（强度调整）
    params：{Tn,Ts,Tt,Gc,disp,...} 输入快照（可序列化值）。
    C05：attempt_id 全局唯一（含随机分量）；提交前先落盘完整输入行与
    attempt_started 事件——进程中断后该尝试可从记录恢复（结果字段留空，
    不得把空字段当作已完成耗时/接受状态）。
    """
    d = _run_dir()
    if d is None:
        return None
    aid = "%s|%s|%s|%s|%s" % (spec, stage, "" if rnd is None else "R%d" % rnd,
                              kind, _uniq_tag())
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    row = {"run_id": _CFG["run_id"],
           "attempt_id": aid,
           "时间": now, "开始时间": now,
           "规范命名": spec, "阶段": stage, "类型": kind,
           "轮次": "" if rnd is None else rnd,
           "父attempt": parent or "", "重试原因": reason,
           "求解目录": job_dir or "", "输入指纹": fp or "",
           "策略版本": policy or _POLICY_VER or "",
           "输出目录": job_dir or ""}
    for pk, col in _PKEYS:
        v = (params or {}).get(pk, (params or {}).get(col))
        row[col] = "" if v is None else ("%.6g" % float(v))
    if disp_orig is not None:
        row["disp_mm"] = "%.6g" % float(disp_orig)
    for k in ("求解rc", "sta状态", "提取rc", "P_peak", "delta_peak",
              "delta_final", "越峰", "偏差", "接受状态", "下一动作",
              "结束时间", "耗时_s"):
        row[k] = ""
    row["params"] = dict(params or {})
    row["disp_orig"] = disp_orig
    row["disp_est"] = disp_est
    _journal(row, "attempt_started")
    with _GUARD:
        _ATTEMPTS[aid] = row
    # 提交前持久化（失败保留内存记录 → batch_end/下次补写，不丢失）
    if not _persist_row(row, replace=False):
        with _GUARD:
            _PENDING[aid] = row
    log_event("attempt_started", spec,
              dict(row))
    return aid


def _uniq_tag():
    import uuid
    return "%04x%s" % (os.getpid() % 0xFFFF, uuid.uuid4().hex[:6])


def end_attempt(attempt_id, result=None, params=None, next_action="",
                job_dir=None):
    """补全 attempt 结果行并落盘（未启用/未知 id 静默忽略）。

    C05：完整响应/评价/真实耗时/求解目录一并保存；CSV 写失败时保留记录进
    补写队列（不先 pop 丢记录），attempt_end 事件携带完整行供跨 run 恢复。
    """
    d = _run_dir()
    if d is None or not attempt_id:
        return
    end_t = time.strftime("%Y-%m-%d %H:%M:%S")
    with _GUARD:
        row = _ATTEMPTS.get(attempt_id) or _PENDING.get(attempt_id)
        if row is None:
            return
    res = dict(result or {})
    row["result"] = res
    row["求解rc"] = "" if res.get("solve_rc") is None else res["solve_rc"]
    row["sta状态"] = res.get("sta") or ""
    row["提取rc"] = "" if res.get("extract_rc") is None else res["extract_rc"]
    for col in ("P_peak", "delta_peak", "delta_final"):
        v = res.get(col)
        row[col] = "" if not isinstance(v, (int, float)) else "%.6g" % v
    if res.get("crossed") is not None:
        row["越峰"] = "是" if res["crossed"] else "否"
    row["偏差"] = ("%.2f%%" % (res["dev"] * 100)) \
        if isinstance(res.get("dev"), (int, float)) else ""
    row["接受状态"] = res.get("acceptance") or ""
    row["下一动作"] = next_action
    for pk, col in _PKEYS:
        v = (params or {}).get(pk, (params or {}).get(col))
        if v is not None:
            row[col] = "%.6g" % float(v)
    row["结束时间"] = end_t
    if job_dir:
        row["求解目录"] = job_dir
        row["输出目录"] = job_dir
    beg = row.get("开始时间") or row.get("时间") or ""
    try:
        t0 = time.mktime(time.strptime(beg, "%Y-%m-%d %H:%M:%S"))
        row["耗时_s"] = "%.1f" % max(time.mktime(
            time.strptime(end_t, "%Y-%m-%d %H:%M:%S")) - t0, 0.0)
    except (ValueError, OverflowError):
        row["耗时_s"] = ""
    # 独立终态记录先持久化；兼容 CSV 被占用不影响跨进程恢复。
    _journal(row, "attempt_end")
    with _GUARD:
        _ATTEMPTS.pop(attempt_id, None)
        _PENDING.pop(attempt_id, None)
        _PENDING[attempt_id] = row        # 先入待写，落盘成功才移除
    ok = _persist_row(row, replace=True)
    _log_attempt_end(row, ok)
    if ok:
        with _GUARD:
            _PENDING.pop(attempt_id, None)
        _flush_pending_locked(exclude=attempt_id)
    else:
        print("[record] [warn] 尝试.csv 未发布（记录保留待补写）：%s" % attempt_id)


def _log_attempt_end(row, ok):
    """attempt_end 事件（完整行）：落盘成功时立即写；失败时由补写路径补发。"""
    if ok:
        _emit_record_event({"type": "attempt_end", "spec": row["规范命名"],
                            "payload": dict(row), "run_id": row["run_id"],
                            "t": row.get("结束时间", "")})
    # 失败时不落事件流（行仍在补写队列，成功后 _flush_pending_locked 补发）


def _persist_row(row, replace):
    """写 尝试.csv：replace=True 时更新同 attempt_id 已有行，否则追加。

    返回 False = 被占用/写锁超时（调用方保留补写队列）；文件内容保持原样。
    """
    path = os.path.join(_run_dir(row["run_id"]), "尝试.csv")
    try:
        with _record_write_lock(path):
            rows = []
            replaced = False
            if os.path.isfile(path):
                try:
                    with open(path, "r", encoding="utf-8-sig",
                              errors="replace") as f:
                        data = list(csv.reader(f))
                except OSError as e:
                    print("[record] [warn] 尝试.csv 读取失败，本条待补写：%r" % e)
                    return False
                if data and [c.strip() for c in data[0][:len(TRY_COLS)]] == TRY_COLS:
                    body = data[1:]
                elif not data:
                    body = []
                else:
                    # 表头异常：归档原件后重建（同 B01 原则，不在坏文件上追加）
                    arch = "%s.corrupt_%s.bak" % (path, time.strftime(
                        "%Y%m%d_%H%M%S"))
                    try:
                        os.replace(path, arch)
                        print("[record] [warn] 尝试.csv 表头异常，已归档 → %s"
                              % arch)
                    except OSError as e:
                        print("[record] [warn] 尝试.csv 表头异常且归档失败：%r"
                              % e)
                        return False
                    body = []
                for r in body:
                    r = (r + [""] * len(TRY_COLS))[:len(TRY_COLS)]
                    if replace and r[1] == row.get("attempt_id"):
                        rows.append([row.get(c, "") for c in TRY_COLS])
                        replaced = True
                    else:
                        rows.append(r)
            if replace and not replaced:
                rows.append([row.get(c, "") for c in TRY_COLS])
            if not replace and replaced:
                pass

            def _do(target):
                with open(target, "w", newline="", encoding="utf-8-sig") as f:
                    w = csv.writer(f)
                    w.writerow(TRY_COLS)
                    w.writerows(rows)
                    if not replace:
                        w.writerow([row.get(c, "") for c in TRY_COLS])

            return v2_sched.safe_write(path, _do)
    except _WriteBusy as e:
        print("[record] [warn] 记录写锁不可用（保留补写队列）：%r" % e)
        return False


def _flush_pending_locked(exclude=None):
    """补写队列落盘（在 _GUARD 外逐条调用 _persist_row；成功后补发事件）。"""
    with _GUARD:
        items = [aid for aid in _PENDING if aid != exclude]
    for aid in items:
        with _GUARD:
            row = _PENDING.get(aid)
        if row is None:
            continue
        if _persist_row(row, replace=True):
            with _GUARD:
                if _PENDING.get(aid) is row:
                    _PENDING.pop(aid, None)
            _log_attempt_end(row, True)


def flush_pending():
    """外部触发补写（批次结束/报告刷新前调用）。"""
    if _CFG["enabled"]:
        # 从所有 run 的落盘记录恢复，结束记录优先，重复刷新只更新同一行。
        for rid in glob_run_ids():
            d = os.path.join(_CFG["root"], rid, "attempt_records")
            if not os.path.isdir(d):
                continue
            records = {}
            for name in sorted(os.listdir(d)):
                if not name.endswith(".json"):
                    continue
                with open(os.path.join(d, name), encoding="utf-8") as f:
                    rec = json.load(f)
                row = rec["payload"]
                aid = row["attempt_id"]
                if aid not in records or rec["type"] == "attempt_end":
                    records[aid] = rec
            for rec in records.values():
                row = rec["payload"]
                if _persist_row(row, replace=True):
                    with _GUARD:
                        _PENDING.pop(row["attempt_id"], None)
                    _emit_record_event(rec)
        _flush_pending_locked()


def _journal(row, etype):
    """不可变完整记录；写失败直接暴露，禁止把未记录的提交当成功。"""
    rec = {"type": etype, "spec": row["规范命名"], "run_id": row["run_id"],
           "t": time.strftime("%Y-%m-%d %H:%M:%S"), "payload": dict(row)}
    d = os.path.join(_run_dir(row["run_id"]), "attempt_records")
    os.makedirs(d, exist_ok=True)
    key = hashlib.sha256(row["attempt_id"].encode()).hexdigest()
    p = os.path.join(d, key + (".end.json" if etype == "attempt_end" else ".start.json"))
    tmp = p + "." + uuid.uuid4().hex + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rec, f, ensure_ascii=False, default=str)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return rec


def _emit_record_event(rec):
    p = os.path.join(_run_dir(rec["run_id"]), "事件.jsonl")
    with _EV_LOCK, v2_sched.file_mutex(p + ".mutex"):
        if os.path.isfile(p):
            with open(p, encoding="utf-8") as f:
                for line in f:
                    try:
                        old = json.loads(line)
                    except ValueError:
                        continue
                    if old.get("type") == rec["type"] and old.get("payload", {}).get("attempt_id") == rec["payload"]["attempt_id"]:
                        return
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")


# ---------------------------------------------------------------------------
# 事件流（append-only JSONL，单行一次写入；未启用 no-op）
# ---------------------------------------------------------------------------
_EV_LOCK = threading.Lock()


def log_event(etype, spec, payload=None, flush=True):
    if not _CFG["enabled"]:
        return
    if etype not in EVENT_TYPES:
        print("[record] [warn] 未知事件类型 %s（仍记录）" % etype)
    d = _run_dir()
    if d is None:
        return
    ev = {"t": time.strftime("%Y-%m-%d %H:%M:%S"), "type": etype,
          "spec": spec, "payload": payload or {}, "run_id": _CFG["run_id"]}
    line = json.dumps(ev, ensure_ascii=False, default=str) + "\n"
    with _EV_LOCK, v2_sched.file_mutex(os.path.join(d, "事件.jsonl.mutex")):
        if not flush:
            return                    # 完整行已入 CSV/补写队列，事件可延迟
        try:
            with open(os.path.join(d, "事件.jsonl"), "a", encoding="utf-8") as f:
                f.write(line)
        except OSError as e:
            print("[record] [warn] 事件写入失败：%r | %s" % (e, etype))


def read_events(run_id=None):
    """读取事件流（报告层用；run_id 缺省 = 当前 run；只读，不创建批次）。"""
    d = os.path.join(_CFG["root"], run_id or _CFG.get("run_id") or "") \
        if _CFG["enabled"] else None
    path = os.path.join(d, "事件.jsonl") if d else None
    evs = []
    if path and os.path.isfile(path):
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    evs.append(json.loads(line))
                except ValueError:
                    continue          # 崩溃遗留的半行：忽略（报告层标注空档）
    return evs


def read_attempts(run_id=None):
    """读取尝试明细（报告层用）。"""
    d = os.path.join(_CFG["root"], run_id or _CFG.get("run_id") or "") \
        if _CFG["enabled"] else None
    path = os.path.join(d, "尝试.csv") if d else None
    rows = []
    if path and os.path.isfile(path):
        with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
            rows = list(csv.DictReader(f))
    return rows


def latest_run():
    if not _CFG["enabled"]:
        return None
    p = os.path.join(_CFG["root"], "最新run.txt")
    if os.path.isfile(p):
        try:
            rid = open(p, encoding="utf-8").read().strip()
            if rid:
                return rid
        except OSError:
            pass
    cands = glob_run_ids()
    return cands[-1] if cands else None


def glob_run_ids():
    if not _CFG["enabled"]:
        return []
    root = _CFG["root"]
    if not os.path.isdir(root):
        return []
    out = [n for n in os.listdir(root)
           if re.match(r"^RUN-\d{8}-\d{6}(-\d{4}-\d{3}(-[0-9a-f]+)?)?$", n)
           and os.path.isdir(os.path.join(root, n))]
    return sorted(out)


def batch_end(note=""):
    flush_pending()
    log_event("batch_end", "", {"note": note})


def end_open_attempts(spec, reason):
    """工况异常/提前失败时结束尚未闭合的尝试；原始输入仍由 journal 保留。"""
    with _GUARD:
        aids = [aid for aid, row in _ATTEMPTS.items()
                if row["规范命名"] == spec and row["run_id"] == current_run()]
    for aid in aids:
        end_attempt(aid, result={"acceptance": "rejected", "error": reason},
                    next_action=reason)


@contextlib.contextmanager
def attempt_guard(attempt_id):
    try:
        yield
    except BaseException as e:
        end_attempt(attempt_id, result={"acceptance": "rejected", "error": repr(e)},
                    next_action="求解/提取异常中断")
        raise
