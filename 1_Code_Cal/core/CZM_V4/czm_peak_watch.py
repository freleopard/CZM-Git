# -*- coding: utf-8 -*-
r"""CZM 求解中越峰实时监测（peak watch）：轮询 <job>.dat 的 *NODE PRINT 块。

原理（「越峰即杀」改造）：
  · CZM 接受判据只需"真峰已过（P 较峰值下降）+ dev 达标"，无需算完整个
    加载窗；确认越峰后由提交方（czm_v3_run.run_job）终止求解器，
    砍掉峰后 60~80% 墙钟时间。
  · 信号源用 .dat 而非 ODB：纯文本、增量写入、无独占锁，可低频 tail；
    ODB 有写锁需 copy 才能读，不适合高频轮询。
  · 判据：维护运行时 P_max（本轮 P 口径绝对值最大者），当连续
    >= n_confirm 个增量帧满足 |P| <= (1-drop)×P_max 且
    P_max >= min_frac×目标P 时判定真峰已过 → triggered。
    伪响应特征是 P 顶在护栏附近不再变化（不下降）——判据只认"下降"，
    天然不误杀；P_max 达不到目标 P 的 min_frac 比例时不启动判定
    （避免初期数值噪声）。
  · P/δ 口径与提取器完全一致（spec 由 czm_v3_builder 写入 meta.json
    的 "peak_watch" 键，按 *NODE PRINT 表头中的 NODE SET 名归位；
    2026-11-25 起力/位移提取点 = 加载点）：
    DCB：P=|RF2_RP_UP|，δ=|U2_RP_UP|（加载点 RP_UP）；
    ENF：P=|RF2_LOAD_NODES|（无辊轴=梁顶加载节点反力 / 辊轴=RP_LOAD 反力），
    δ=|U2_LOAD_NODES|。支点/固定端反力仍打印仅作诊断。

仅在主控 python 进程内以守护线程运行；.dat 未产出 / 解析不到帧 /
任何解析异常一律静默跳过——监控绝不干扰求解。
"""

import os
import re
import threading
import time

# 表头行：THE FOLLOWING TABLE IS PRINTED FOR NODES BELONGING TO NODE SET <name>
_SET_RE = re.compile(r"NODE SET\s+([A-Za-z0-9_.\-]+)", re.IGNORECASE)
# 数据行：<节点号> <U2> <RF2>（*NODE PRINT 输出，每集合单节点，逐增量一表）
_ROW_RE = re.compile(r"^\s*(\d+)\s+([-+0-9.eEdD]+)\s+([-+0-9.eEdD]+)\s*$")


def _num(s):
    """Abaqus .dat 数值转 float（兼容 D 指数）。"""
    return float(s.replace("D", "E").replace("d", "e"))


def _short(setname):
    """集合名归一（去实例/装配前缀、大写）：

    Part-1-1.LOAD_NODES → LOAD_NODES；★ 实测 .dat 表头带装配前缀
    ASSEMBLY_LOAD_NODES（首跑实测发现）→ 一并剥掉。
    """
    nm = str(setname).upper().split(".")[-1]
    if nm.startswith("ASSEMBLY_"):
        nm = nm[len("ASSEMBLY_"):]
    return nm


class PeakWatcher(object):
    """单作业的 .dat 越峰监控线程（start 前不读文件；stop 后退出）。"""

    def __init__(self, job_dir, job, target_p, spec, drop=0.01, min_frac=0.30,
                 poll_sec=60.0, n_confirm=3):
        self._dat = os.path.join(job_dir, job + ".dat")
        self._target = float(target_p) if target_p else None
        self._p_sets = [_short(s) for s in (spec.get("p") or [])]
        dspec = spec.get("d") or {}
        self._d_mode = dspec.get("mode")
        self._d_sets = [_short(s) for s in (dspec.get("sets") or [])]
        self._sets = list(dict.fromkeys(
            [_short(s) for s in (spec.get("sets") or [])]
            or (self._p_sets + self._d_sets)))   # 缺 sets 键 → 按 p+d 派生
        self._drop = float(drop)
        self._min_frac = float(min_frac)
        self._interval = float(poll_sec)
        self._n_confirm = max(1, int(n_confirm))
        # 最后一张表的集合 = 帧边界（*NODE PRINT 表按 spec["sets"] 顺序落盘）
        self._last_set = self._sets[-1]
        self._stop_evt = threading.Event()
        self._done_evt = threading.Event()
        self._lock = threading.Lock()
        self._pending = {}              # 当前帧：set -> (U2, RF2)
        self._cur_set = None            # 当前表头对应的集合名
        self._p_max = 0.0
        self._n_drop = 0
        self._info = {"triggered": False, "p_max": None, "p_kill": None,
                      "delta_kill": None, "n_frames": 0, "armed": False,
                      "target_p": self._target, "kill_time": None}

    # ---- 对外接口 --------------------------------------------------------
    def start(self):
        t = threading.Thread(target=self._run, name="peak-watch")
        t.daemon = True
        t.start()
        return self

    def stop(self):
        self._stop_evt.set()

    def join(self, timeout=None):
        self._done_evt.wait(timeout)

    def result(self):
        with self._lock:
            return dict(self._info)

    # ---- 线程主体 --------------------------------------------------------
    def _run(self):
        offset = 0                       # 已消费的字节偏移（增量式 tail）
        while not self._stop_evt.is_set():
            try:
                offset = self._poll(offset)
            except Exception:
                pass                     # 任何异常静默跳过，不干扰求解
            self._stop_evt.wait(self._interval)
        self._done_evt.set()

    def _poll(self, offset):
        try:
            size = os.path.getsize(self._dat)
        except OSError:
            return offset                # .dat 尚未产出：静默跳过
        if size <= offset:
            return offset
        with open(self._dat, "rb") as f:
            f.seek(offset)
            raw = f.read()
        # latin-1：1 字节 == 1 字符，字节偏移与字符偏移一致（.dat 为 ascii）
        lines = raw.decode("latin-1", errors="replace").split("\n")
        consumed = 0
        for ln in lines[:-1]:            # 末段可能不完整 → 留待下次读
            consumed += len(ln) + 1
            self._feed_line(ln)
        return offset + consumed

    def _feed_line(self, ln):
        ln = ln.strip("\r").strip()
        m = _SET_RE.search(ln)
        if m:
            nm = _short(m.group(1))
            if nm in self._pending:
                # 新帧的表已开始：上一帧若完整则补评（兼容任意表序），否则丢弃
                if all(s in self._pending for s in self._sets):
                    self._evaluate_frame(self._pending)
                self._pending = {}
            self._cur_set = nm
            return
        m = _ROW_RE.match(ln)
        if not m:
            return
        if self._cur_set in self._sets:
            self._pending[self._cur_set] = (_num(m.group(2)), _num(m.group(3)))
            # 帧边界：同一增量的各集合表按 spec["sets"] 顺序相邻落盘，
            # 仅当最后一张表的数据行到达且本帧各集合齐全时才评一帧——
            # 防止逐行求值把新帧 P 与旧帧 δ/P 混拼（会造成 P 虚高假峰）。
            if self._cur_set == self._last_set \
                    and all(s in self._pending for s in self._sets):
                self._evaluate_frame(self._pending)
                self._pending = {}

    # ---- 帧 evaluate -----------------------------------------------------
    def _evaluate_frame(self, frame):
        p = sum(abs(frame[s][1]) for s in self._p_sets)
        if self._d_mode == "diff" and len(self._d_sets) == 2:
            d = frame[self._d_sets[0]][0] - frame[self._d_sets[1]][0]
        elif self._d_mode == "abs" and self._d_sets:
            d = abs(frame[self._d_sets[0]][0])
        else:
            d = None
        self._evaluate(p, d)

    def _evaluate(self, p, d):
        with self._lock:
            info = self._info
            info["n_frames"] += 1
            if p > self._p_max:
                self._p_max = p          # 新高：回落计数清零
                self._n_drop = 0
            armed = bool(self._target
                         and self._p_max >= self._min_frac * self._target)
            info["armed"] = armed
            info["p_max"] = self._p_max
            info["p_kill"] = p
            info["delta_kill"] = d
            if armed and self._p_max > 0 \
                    and p <= (1.0 - self._drop) * self._p_max:
                self._n_drop += 1
                if self._n_drop >= self._n_confirm:
                    info["triggered"] = True
                    info["kill_time"] = time.time()
                    self._stop_evt.set()   # 已确认越峰：监控即收工
            else:
                self._n_drop = 0
