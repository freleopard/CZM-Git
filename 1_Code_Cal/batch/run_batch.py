# -*- coding: utf-8 -*-
r"""Some 派生版主控：测试抽取 → VCCT → CZM → 汇总（唯一调参入口）。

批量化主控：代码自包含（公共核心包 core/），
结果写入独立结果根，迭代从 R1 起算。
关键口径预设：RUN_TIP_LEN=0.05、RUN_KS_MODE=equal_kn、
RUN_TRIAL_SPECS/RUN_VCCT_ONLY_SPECS 的批次名单。

数据流（★ 4b 起：工况/叠层/几何/材料卡全部由 config\specimen_config.xlsx 三表驱动）：
  1. test    ：按 cases 表逐工况解析 0_Test\<test_file> 合成曲线 → <OUT>\test_extract.csv
               （规范命名 + 目标 P/δ；材料卡按 cases.mat_card 读 0_MAT/）
  2. vcct    ：逐工况 VCCT（generate → submit → extract → report）→ Gc
  3. czm     ：DCB 迭代 Tn → 同组 ENF 回填 Tn 迭代 Ts（Gc 取本套 VCCT），
               链式并行：每工况一条 VCCT→CZM 链，共享作业槽
  4. report  ：V2_summary.csv / V2_参数.csv / report\（只读重建，可随时单独运行）

续算：已完成 VCCT 摘要、已收敛 CZM 轮次自动跳过；失败记入 failed.csv
（历史留痕，不驱动重试）。求解未完成但未越过峰值的轮次按候选值处理，不计入正式交付。

运行方式：
  python run_some.py                          # 按 RUN_STAGES 顺序执行（缺省全量）
  python run_some.py test                     # 单阶段
  python run_some.py vcct --cases AD_D        # 按规范命名子串临时过滤（优先于名单）
  python run_some.py report                   # 只读重建报告，不求解
  python run_some.py selftest                 # 模型生成自检（临时目录，不碰求解器）

结果目录结构（RUN_OUT_ROOT）：
  test_extract.csv / V2_summary.csv / V2_参数.csv / failed.csv
  VCCT\<VCCT-规范名>\     inp/meta/run/摘要；VCCT\Gc_summary.csv
  CZM\CZM-<规范名>-R<n>\  每轮 inp/meta/run/提取；CZM\迭代记录\*.csv
  report\                 汇总报告、阶段报告、P–δ 图、快照
"""

import argparse
import csv
import json
import os
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

_HERE = os.path.dirname(os.path.abspath(__file__))
_CORE = os.path.normpath(os.path.join(_HERE, "..", "core"))   # 公共核心包（v2_* / VCCT / CZM_V4）
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)

# ===========================================================================
# 1. 路径与输入输出（唯一定义处；子模块经 configure() 注入）
# ===========================================================================
_PROJ_ROOT = os.path.dirname(_HERE)                                   # 计算工程根 = 1_Code_Cal（core/batch/config 在此）
_REPO_ROOT  = os.path.dirname(_PROJ_ROOT)                             # 仓库根（0_Test/0_MAT/结果目录在仓库层）
RUN_PROJECT_ROOT = _PROJ_ROOT
RUN_TEST_DIR   = os.path.join(_REPO_ROOT, "0_Test")                   # 试验数据（新链路按 cases 表取文件）
RUN_MAT_DIR    = os.path.join(_REPO_ROOT, "0_MAT")                    # ★ 新体系材料卡（MAT_LC*.inp，按 cases.mat_card 直取）
RUN_OUT_ROOT   = os.path.join(_REPO_ROOT, "1_Code_Cal_Result")        # 本批结果根（无日期编号）

# 历史结果根（仅归档，不参与本批）。RUN_USE_V1_HISTORY=False 时不注入
# external_roots，Gc / DCB Tn / CZM 迭代历史全部只读本批结果根，从 R1 起算。
RUN_V1_RESULT_ROOT = os.path.join(_REPO_ROOT, "1_Code_Cal_Result", "archive_v1")
RUN_USE_V1_HISTORY = False

# 公共核心包：求解器构建/提交/提取实现
RUN_VCCT_CODE = os.path.join(_CORE, "VCCT")
RUN_CZM_CODE  = os.path.join(_CORE, "CZM_V4")

# ===========================================================================
# 2. 运行范围：跑什么、跑哪些工况
# ===========================================================================
RUN_STAGES = [
    # "test", 
    # "vcct", 
    "czm",
    # "report",
    ]   # report 可按需加入；CLI 单阶段名可覆盖此列表
#   test  = 按 cases 表重抽 data/ 的 P/δ 目标（新增/更新合成数据后必须重跑）
#   vcct  = 逐工况求 Gc（已有效的摘要自动跳过）
#   czm   = DCB/Tn → ENF/Ts 链式迭代（已收敛轮次自动跳过）
#   report = 只读重建 V2_summary.csv / V2_参数.csv / report\

RUN_TRIAL_SPECS = []          # 空 = cases 表全部可运行工况（LC1/LC2/LC2B/LC3）
RUN_VCCT_ONLY_SPECS = []      # 仅算 VCCT 不进 CZM 的工况（现 7 工况均已成对，无）
RUN_ENF_AUTO_DCB = True       # ENF 名单自动补同组 DCB（ENF 的 Tn 来自 DCB 收敛值）
# ★ 退出结果集（2026-11-26 用户定案）：LC1-CFRP-ENF 贴合闭合接触损伤激活后
#   平衡死墙（建模层未决，接触抖动已修但 Ts=60 于 t=0.0668 不收敛，稳定化
#   途径已排除，见 DECISIONS）→ 不进标定/报告/交付，历史轮在 _bak_LC1ENF_chatter。
RUN_SKIP_SPECS = ("LC1-CFRP-ENF",)
# 临时只算某工况：python run_batch.py vcct --cases LC2（子串，优先于以上名单）

# ===========================================================================
# 3. 模型口径：网格、裂尖、界面本构、判定门
# ===========================================================================
RUN_DX = None                 # None = 分区共节点网格 X_BANDS（裂纹带 dx≈16.7 μm）；数值 = 退回均匀网格
RUN_TIP_LEN = 0.05            # 裂尖放松段 mm 缺省占位（VCCT NTIED / CZM 内聚段末端
                              #   friction-only）；★ 新链路实值取自 geometry 表
                              #   tip_len（apply_case_model 注入覆盖此处）
RUN_OUTPUT_EVERY = 1          # 场输出：每 n 增量一帧写入 ODB（当前完整帧，体积/耗时随之增大）
RUN_HISTORY_EVERY = 1         # 历史输出：每 n 增量一条（P–δ / peak-watch 数据源，勿调大）

RUN_K_SCALE = 1.0             # Kn 基准：scale·E_AD/t（物理值，不按 DCB/ENF 分档缩放）
RUN_K_SCALE_ENF = 1.0         # 兼容注入项，保持与 RUN_K_SCALE 相同
RUN_KS_MODE = "equal_kn"      # equal_kn：Ks=Kt=Kn；modulus_thickness：Ks=Kt=G_AD/t（V2 旧口径）
RUN_CEILING_GATE = "warn"     # ENF 天花板预算判定门：warn=只打印预警，off=关闭（不阻断计算）
RUN_GC_INV = True             # ★ Gc 能量自洽反演（2026-11-25 定案）：VCCT ENRRT 提取值
                              #   随裂尖构型漂移 ×3 无收敛（0.357~1.099 实测），不作物理锚；
                              #   试验峰值为准绳按 P∝√Gc 反演 Gc（探针缩放误差 1~2%），
                              #   VCCT Gc 降级为初值。False = 原口径（Gc 锁定 VCCT 值）

# ===========================================================================
# 4. CZM 迭代：初值/上限/护栏/容差
# ===========================================================================
RUN_TOL = 0.05                # 收敛判据：|P_peak − 目标P| / 目标P ≤ 5%
RUN_MAX_ROUNDS = 8            # 每工况单模式最多迭代轮次
RUN_TN_INIT = 20.0            # DCB 的 Tn 初值 (MPa)
RUN_TS_INIT = 60.0            # ENF 的 Ts 初值 (MPa)
RUN_TS_CAP = 500.0            # ENF 割线外推上限 (MPa)，容纳 A-CU 系渐近拟合的高 Ts 需求
RUN_GUARD_SCALE = 2.0         # 伪响应护栏：×max(1.02×VCCT 峰, 1.05×目标P)；放宽以让 D 组跑通

# ===========================================================================
# 5. 位移加载：幅值与放大兜底
# ===========================================================================
RUN_DISP_DCB = 1.2            # 兜底位移 (mm)，仅 test_extract.csv 缺 δ 时使用
RUN_DISP_ENF = 0.5            # 兜底位移 (mm)，同上
RUN_DISP_FACTOR_DCB = 1.20    # 实际加载 δ = 测试峰值位移均值 × 该系数（稍过峰值）
RUN_DISP_FACTOR_ENF = 3.0     # ENF 系数（20261124 实跑修正：原 0.80 窗口太短——
                              #   ENF 的 P 由梁弯曲刚度决定、对 Ts 脱钩（Ts 111.6→500
                              #   P 38.90→38.95 不动；Ts 360→180 P 分毫不差且无损伤），
                              #   峰由 Gc 控制且需裂纹大量扩展，峰位移 ≈3~9mm 而窗口
                              #   仅 1.1~1.4mm → 迭代器误判"强度不合适"在错误维度调参。
                              #   窗口放大后尾段由 peak-watch（armed 0.30）截断）
RUN_DISP_ESCALATE = 1.1       # 未越峰时每次放大倍数（不消耗迭代轮次，最多 2 次）
RUN_DISP_ESCALATE_CAP = 10.0  # 放大后位移上限 (mm)（原 5.0：配合 ENF 大窗口口径）
RUN_ENF_ROLLER = False        # False = 节点三点加载（当前口径）；True = 辊轴加载

# ===========================================================================
# 6. 求解资源与进程管理
# ===========================================================================
RUN_CPUS = 1                  # 单个 Abaqus 作业核数
RUN_PARALLEL = 3              # 共享作业槽数（VCCT 与 CZM 共用），同时运行的作业上限
RUN_STAGGER = 5.0             # 作业提交错峰间隔 (s)，避免同时抢占许可证
RUN_MEMORY = "4 gb"           # 单作业内存上限
RUN_ABAQUS_EXE = os.environ.get(
    "CZM_ABAQUS_EXE", r"E:\Basic_Tools\ABAQUS\SIMULIA\Commands\abaqus.bat")  # 本机 Abaqus 2026
RUN_KILL_LEFTOVER = True      # 启动时检测并清理残留求解进程；多批次同机运行请改 False
                              #   A01 提醒：按进程名无法确认归属，曾有误杀先例

# ===========================================================================
# 7. 越峰即杀（重新启用：提高门槛 + 延长下降段 + ENF 能量平衡兜底）
#    旧教训：MIN=0.30 时伪峰（83% 目标 P）曾误杀两个 DRY-ENF 工况；
#    现 MIN=0.85 挡低伪峰，DROP/CONFIRM 保证峰后有足够下降段。
# ===========================================================================
RUN_PEAK_WATCH = True         # True = 监控 .dat 确认越峰后终止求解器；False = 算完整加载窗
RUN_PEAK_DROP = 0.04          # 下降判据：|P| ≤ (1−drop)×P_max（多降 4% 才杀，延长下降段）
RUN_PEAK_MIN = 0.30           # armed 门槛：P_max ≥ 该比例×目标P（挡初期数值噪声；
                              #   原 0.85 会漏杀"峰值低于 0.85×目标"轮次的长尾段
                              #   ——如强度略低、峰在 0.6×目标的轮次全程白算。
                              #   杀判据本身只认下降确认（drop+连续 n 帧），
                              #   顶住不降的伪峰天然不触发，门槛无需再挡）
RUN_PEAK_CONFIRM = 6          # 连续 n 个增量满足下降判据才确认（抗单增量振荡）
RUN_POLL_SEC = 60             # .dat 轮询间隔 (s)
#   被杀轮按"已越峰 + dev 达标 + ENF E_bal=0.6~1.5"宽判交付。
# ===========================================================================

import v2_cases
import v2_czm
import v2_report
import v2_sched
import v2_vcct

_FAIL_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# 失败记录（流水线规则 10：有问题跳过并记录；多线程写同一 CSV 加锁）
# ---------------------------------------------------------------------------
def record_fail(spec, stage, reason):
    path = os.path.join(RUN_OUT_ROOT, "failed.csv")
    ok = False
    with _FAIL_LOCK:
        try:
            ok = _append_failed_csv(path, spec, stage, reason)
        except Exception as e:                # 失败记录不得让流水线崩溃，但必须显式告警
            print("[warn] failed.csv 写入失败（本次失败仅打印，未落盘）：%s/%s/%s | %r"
                  % (spec, stage, reason, e))
    if ok is False:
        # 失败补写通道（批次二）：failed.csv 未发布 → 事件流留痕，
        # 报告层聚合时从记录层补写，不依赖单一 CSV 来源
        try:
            import v2_report_store as _store
            _store.log_event("fail_csv_pending", spec,
                             {"stage": stage, "reason": reason})
        except Exception:
            pass


_FAIL_HEADER = ["时间", "规范命名", "阶段", "原因"]


def _load_failed_rows(path):
    """读取 failed.csv 现有数据行（表头契约校验；异常向上抛，禁止覆盖旧文件）。"""
    with open(path, "r", encoding="utf-8-sig", errors="replace") as rf:
        data = list(csv.reader(rf))
    if not data:
        return []
    head = [c.strip() for c in data[0][:len(_FAIL_HEADER)]]
    if head != _FAIL_HEADER:
        raise RuntimeError("failed.csv 表头异常（首行 %r），不符合四列契约"
                           % (data[0][:len(_FAIL_HEADER)],))
    return data[1:]


def _append_failed_csv(path, spec, stage, reason):
    """B01：failed.csv 契约 = 表头固定首行 + 数据行；单次原子重写。

    · 追加 = 表头 + 全部旧数据行 + 新行（旧实现"先写新行再补旧内容"导致
      第二次写入后数据行跑到表头前面，DictReader 读不到正常列——已修复）；
    · 旧文件读取失败（OSError，如被占用）→ 保持原文件字节不变，明确告警；
    · 表头异常（含 B01 已损坏的文件）→ 先把原件归档为 *.corrupt_*.bak 再重建，
      不在损坏文件上继续追加。
    """
    old_rows = []
    if os.path.isfile(path):
        try:
            old_rows = _load_failed_rows(path)
        except RuntimeError as e:          # 表头异常：先归档损坏原件，再重建
            arch = "%s.corrupt_%s.bak" % (path, time.strftime("%Y%m%d_%H%M%S"))
            try:
                os.replace(path, arch)
                print("[warn] failed.csv 表头异常，已归档原件 → %s；本次重建新文件"
                      "（历史记录见归档）：%s" % (arch, e))
                old_rows = []
            except OSError as e2:
                raise RuntimeError("failed.csv 表头异常且归档失败（文件被占用？），"
                                   "本次失败仅打印：%s | 归档错误：%r" % (e, e2))
        except OSError as e:               # 读取失败：禁止覆盖（B01 验收要求）
            print("[warn] failed.csv 读取失败，本次失败未写入（原文件字节保持不变，"
                  "请解除占用后重跑补齐）：%r | %s/%s/%s" % (e, spec, stage, reason))
            return False

    def _do(target):
        with open(target, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(_FAIL_HEADER)       # 表头恒为第一行
            w.writerows(old_rows)          # 旧记录行在前
            w.writerow([time.strftime("%Y-%m-%d %H:%M:%S"), spec, stage, reason])

    ok = v2_sched.safe_write(path, _do)    # 原子发布；被占用时明确"未发布"
    if not ok:
        print("[warn] failed.csv 未发布（保留上份），本次失败仅打印：%s/%s/%s"
              % (spec, stage, reason))
    return ok


# ---------------------------------------------------------------------------
# 阶段
# ---------------------------------------------------------------------------
def _filter(cases, spec):
    """按规范命名子串过滤；spec 支持单字符串或名单列表（RUN_TRIAL_SPECS）。"""
    n_all = len(cases)
    if not spec:
        cases = list(cases)
    else:
        specs = list(spec) if isinstance(spec, (list, tuple)) else [spec]
        cases = [c for c in cases if any(s.lower() in c["spec"].lower() for s in specs)]
        print("[matrix] 过滤 %s → %d/%d 个工况" % (specs, len(cases), n_all))
    # 退出结果集（RUN_SKIP_SPECS）：任何名单/过滤组合下都不参与计算
    n0 = len(cases)
    cases = [c for c in cases if not any(s in c["spec"] for s in RUN_SKIP_SPECS)]
    if len(cases) != n0:
        print("[matrix] [skip] 退出结果集 %s → 剔除 %d 个工况（%d/%d）"
              % (list(RUN_SKIP_SPECS), n0 - len(cases), len(cases), n0))
    return cases


def _ceiling_report(cases):
    """★ VCCT 阶段算完后的判定：ENF 天花板预算一览（目标 P vs k·√Gc）。

    k 与判定阈值复用 v2_czm._CEILING_K（V4 实测标定）；k 随臂刚度/口径
    有偏差，作筛选用。逐工况的 δ0/δf 与逐轮判定见 v2_czm 的 [gate] 输出。
    """
    rows = []
    for c in cases:
        if c["load_type"] != "ENF":
            continue
        try:
            vs = v2_vcct.read_summary(c["vcct_job"])
        except Exception:
            vs = None
        if not vs or not v2_vcct.usable(vs):
            continue
        gc = float(vs["Gc"])
        p_ceil = v2_czm._CEILING_K * (gc ** 0.5)
        ratio = float(c["target_P"]) / p_ceil
        tag = ("★不可达预警" if ratio >= 1.0 else
               "贴顶预警" if ratio >= 0.93 else "正常")
        rows.append((ratio, c["spec"], gc, p_ceil, float(c["target_P"]), tag))
    if not rows:
        return
    print("[gate] == VCCT 后判定：ENF 天花板预算（目标 P vs %.1f·√Gc）=="
          % v2_czm._CEILING_K)
    for _, spec, gc, p_ceil, target, tag in sorted(rows, reverse=True):
        print("[gate]   %-18s Gc=%.4f → P_ceiling≈%6.1f vs 目标 %6.1f → %s"
              % (spec, gc, p_ceil, target, tag))


def _ensure_dcb_specs(specs, all_cases):
    """★ Some 接口：ENF 的 Tn 依赖同组 DCB，名单缺同组 DCB 时自动补入。

    ★ 4b 新命名（LC2-AL-ENF 等）：工况末段即模式 → 同组 DCB 名 =
    spec 去掉模式段 + "-DCB"（同组 = 同 case_id/材料卡，见 v2_cases 分组约定）。
    独立新结果根无历史且不外借旧结果 → 同组 DCB 必须在名单内从头标定
    （VCCT→CZM 链式）；补入项打印说明，删除容易。
    """
    out = list(specs)
    added = []
    for c in all_cases:
        if c["load_type"] != "ENF":
            continue
        if not any(s.lower() in c["spec"].lower() for s in specs):
            continue
        dcb_spec = "%s-DCB" % c["spec"].rsplit("-", 1)[0]
        if not any(s.lower() in dcb_spec.lower() for s in out):
            out.append(dcb_spec)
            added.append(dcb_spec)
    if added:
        print("[matrix] ENF 依赖同组 DCB（RUN_ENF_AUTO_DCB=True）→ 自动补入：%s"
              % ", ".join(added))
    return out


# 残留 Abaqus 进程名（上批中断后可能残留在后台，占用 ODB/工作目录）
# 自动终止仅限求解器/驱动类；ABQcaeK.exe（CAE 图形内核，可能有未保存模型）只警告不杀
_ABAQUS_KILL = ("standard.exe", "explicit.exe", "abaqus.exe", "abaqus.png",
                "abqlauncher.exe", "abq2023.exe", "abq2026.exe")
_ABAQUS_WARN_ONLY = ("abqcaek.exe",)


def _check_leftover_abaqus(kill=False):
    """批次开始前检测残留 Abaqus 进程并打印提醒（A01：不再自动终止任何进程）。

    kill 参数仅为兼容旧调用保留，已不起作用。按进程名无法确认归属（可能是
    其他批次的正常求解），自动 taskkill 曾误杀任务 → 现仅提醒人工处理。
    同名工况的跨进程保护由 v2_sched.case_lock 承担：第二个批次对占用工况
    拒绝提交（CaseBusy）而非终止对方。
    """
    import re as _re
    import subprocess
    try:
        out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, timeout=30).stdout or ""
    except Exception as e:
        print("[run] [warn] 残留进程检测失败（跳过）：%r" % e)
        return
    all_hits = [(m.group(1), m.group(2))
                for m in _re.finditer(r'"([^"]+)","(\d+)"', out)
                if m.group(1).lower() in _ABAQUS_KILL + _ABAQUS_WARN_ONLY]
    if not all_hits:
        return
    print("[run] [warn] 检测到 %d 个 Abaqus 进程（可能是其他批次/正常任务，"
          "本程序不会自动终止）：" % len(all_hits))
    for name, pid in all_hits:
        print("         %s (PID %s)" % (name, pid))
    print("[run] [warn] 如确认属残留进程，请人工核实后手动结束；"
          "同工况重复提交已由工况锁拒绝（CaseBusy）")


def stage_report_only(tol=None):
    """★ C04：report 专用只读入口（main(['report']) 直达，不经 stage_all）。

    · 不插入 test、不调用 ensure_cards / extract_tests / read_stacks、
      不强制读取当前基础信息 xlsx——只从归档 test_extract.csv 重建工况表；
    · 缺归档工况表 → 明确报错退出（不自动重抽）；
    · 记录层以只读方式打开历史记录（可恢复事件/attempt，不创建求解批次）；
    · 独立统计与报告使用同一归档目标与批次策略（tol 优先取批次清单）。
    """
    import v2_report_store as _store
    tol = RUN_TOL if tol is None else float(tol)
    csv_path = os.path.join(RUN_OUT_ROOT, "test_extract.csv")
    if not os.path.isfile(csv_path):
        print("[report] [error] 缺归档工况表 %s——report 为只读入口，不自动重抽；"
              "请先运行 test 阶段生成归档" % csv_path)
        return 2
    # ★ 4b：归档工况表双格式（材料卡列 = 新 config 链路；AD类型列 = 旧链路）
    if "材料卡" in _read_csv_header(csv_path):
        _rows, all_cases = v2_cases.load_test_extract_config(csv_path)
    else:
        _rows, all_cases = v2_cases.load_test_extract(csv_path)
    print("[report] 只读归档工况表：%s（可运行工况 %d 个）" % (csv_path, len(all_cases)))
    _store.configure_readonly(RUN_OUT_ROOT)
    # 批次策略优先：tol/策略版本取最近批次清单（缺省回落 RUN_TOL 默认）
    rid = _store.current_run() or _store.latest_run()
    if rid:
        try:
            man = json.load(open(os.path.join(RUN_OUT_ROOT, "report", "记录",
                                              rid, "批次清单.json"),
                                 encoding="utf-8"))
            if man.get("tol"):
                tol = float(man["tol"])
            print("[report] 批次 %s：tol=%.0f%%，policy=%s"
                  % (rid, tol * 100, man.get("policy_version") or "-"))
        except (OSError, ValueError, KeyError):
            print("[report] [warn] 批次清单不可读（%s），tol 使用当前默认 %.0f%%"
                  % (rid, tol * 100))
    else:
        print("[report] [warn] 无批次记录，tol 使用当前默认 %.0f%%" % (tol * 100))
    v2_report.build(RUN_OUT_ROOT, all_cases, tol=tol)
    return 0


def _read_csv_header(path):
    with open(path, "r", encoding="utf-8-sig") as f:
        return next(csv.reader(f), [])


def stage_all(stages, spec_filter=None, rounds=None, tol=None, dx=None):
    os.makedirs(RUN_OUT_ROOT, exist_ok=True)
    # C04：材料卡/叠层属于求解阶段依赖——report 阶段不再读配置。
    # ★ 4b：不再生成占位卡（materials/ 四张卡按 cases.mat_card 直取，
    #   缺卡在工况表就绪后统一校验报错）。
    # A12：试验抽取仅在 test 阶段或归档 CSV 缺失时执行；
    # 其余阶段（vcct/czm/report）只读已归档 test_extract.csv 重建工况表，
    # 报表/统计不再重写该 CSV，杜绝口径漂移
    csv_path = os.path.join(RUN_OUT_ROOT, "test_extract.csv")
    if "test" in stages or not os.path.isfile(csv_path):
        if "test" not in stages:
            # C04：非 test 阶段缺归档 → 明确待核验/错误，不自动重抽
            print("[run] [error] 缺归档工况表 %s 且本批次不含 test 阶段——"
                  "请先运行 test 阶段（不自动重抽）" % csv_path)
            return 2
        _rows, all_cases = v2_cases.extract_tests_config(RUN_TEST_DIR, csv_path)
    else:
        # 兼容两种归档格式：新（材料卡列）走 config 链路，旧（AD类型列）走旧链路
        if "材料卡" in _read_csv_header(csv_path):
            _rows, all_cases = v2_cases.load_test_extract_config(csv_path)
        else:
            _rows, all_cases = v2_cases.load_test_extract(csv_path)
        print("[test] 只读归档工况表：%s（可运行工况 %d 个；如需重抽请运行 "
              "test 阶段）" % (csv_path, len(all_cases)))
    # cases = 试算名单过滤后的运行集；all_cases = 全量（同组 DCB 索引/报告用；
    # 隔离 V1 后 ENF 的 Tn 只能来自同组 DCB → 名单含 ENF 时必须含同组 DCB）
    if spec_filter:
        # CLI 临时过滤（--cases）：优先于 RUN_TRIAL_SPECS。★ 修复：
        # 原 list(spec_filter) 对字符串按字符拆散（"AD_D"→['A','D','_','D']），
        # 每个规范命名都含 '_' → 过滤失效等于全选。现支持逗号分隔多子串，
        # 且同样经 _ensure_dcb_specs 自动补 ENF 同组 DCB（缺 DCB 则 CZM 必失败）。
        specs = ([s.strip() for s in spec_filter.split(",") if s.strip()]
                 if isinstance(spec_filter, str) else list(spec_filter))
        specs = _ensure_dcb_specs(specs, all_cases) if RUN_ENF_AUTO_DCB else specs
    else:
        specs = (_ensure_dcb_specs(RUN_TRIAL_SPECS, all_cases)
                 if RUN_ENF_AUTO_DCB else list(RUN_TRIAL_SPECS))
    cases = _filter(all_cases, specs)
    print("=" * 70)
    print("[matrix] %d 个工况（specimen_config cases 表驱动）| 阶段 %s"
          % (len(cases), " → ".join(stages)))
    for c in cases[:12]:
        print("  %-24s %-4s %-4s P=%.5g N/mm  δ=%.4g mm（%s）"
              % (c["spec"], c["interface"], c["load_type"], c["target_P"],
                 c["target_disp"], c["src_file"]))
    if len(cases) > 12:
        print("  ... 其余 %d 个略（详见 test_extract.csv）" % (len(cases) - 12))
    print("=" * 70)

    # ★ 4b：叠层/几何随 apply_case_model 按案例配置注入（不再读基础信息表）；
    # 材料卡按 cases.mat_card 直取——求解阶段先统一校验齐备性（缺卡提前报错）
    if ("vcct" in stages) or ("czm" in stages):
        for c in all_cases:
            v2_cases.card_path(c, RUN_MAT_DIR)
    stacks = None
    dx = RUN_DX if dx is None else dx
    tol = RUN_TOL if tol is None else tol
    rounds = RUN_MAX_ROUNDS if rounds is None else rounds

    rc = 0
    if ("vcct" in stages) or ("czm" in stages):
        _check_leftover_abaqus(kill=RUN_KILL_LEFTOVER)   # 残留进程防护
        # C03：工况终态回填钩子（VCCT 与 CZM 共用同一刷新入口；只扫该工况）
        def _refresh_report(case):
            v2_report.update_case(RUN_OUT_ROOT, case, tol=tol, cases=all_cases)

        # VCCT 配置：vcct 阶段要跑作业；czm 阶段也要——v2_czm 会读 VCCT 的 Gc 摘要
        # （read_summary 依赖 v2_vcct._OUT_ROOT，未配置时为 None → TypeError）
        v2_vcct.configure(vcct_code_dir=RUN_VCCT_CODE,
                          out_root=os.path.join(RUN_OUT_ROOT, "VCCT"),
                          dx=dx, relax_len=RUN_TIP_LEN,
                          output_every=RUN_OUTPUT_EVERY, exe=RUN_ABAQUS_EXE,
                          cpus=RUN_CPUS, memory=RUN_MEMORY,
                          parallel=RUN_PARALLEL, stagger=RUN_STAGGER,
                          external_roots=((os.path.join(RUN_V1_RESULT_ROOT, "VCCT"),)
                                          if RUN_USE_V1_HISTORY else ()),
                          report_hook=_refresh_report)
    if "czm" in stages:
        v2_czm.configure(czm_code_dir=RUN_CZM_CODE,
                         out_root=os.path.join(RUN_OUT_ROOT, "CZM"),
                         dx=dx, relax_len=RUN_TIP_LEN,
                         output_every=RUN_OUTPUT_EVERY,
                         history_every=RUN_HISTORY_EVERY,
                         k_scale=RUN_K_SCALE, k_scale_enf=RUN_K_SCALE_ENF,
                         ks_mode=RUN_KS_MODE, ceiling_gate=RUN_CEILING_GATE,
                         gc_inv=RUN_GC_INV,
                         exe=RUN_ABAQUS_EXE, cpus=RUN_CPUS, memory=RUN_MEMORY,
                         parallel=RUN_PARALLEL, stagger=RUN_STAGGER,
                         tol=tol, max_rounds=rounds,
                         tn_init=RUN_TN_INIT, ts_init=RUN_TS_INIT,
                         ts_cap=RUN_TS_CAP, disp_dcb=RUN_DISP_DCB,
                         disp_enf=RUN_DISP_ENF,
                         disp_factor_dcb=RUN_DISP_FACTOR_DCB,
                         disp_factor_enf=RUN_DISP_FACTOR_ENF,
                         disp_escalate=RUN_DISP_ESCALATE,
                         disp_escalate_cap=RUN_DISP_ESCALATE_CAP,
                         guard_scale=RUN_GUARD_SCALE,
                         peak_watch=RUN_PEAK_WATCH, peak_drop=RUN_PEAK_DROP,
                         peak_min=RUN_PEAK_MIN, peak_poll=RUN_POLL_SEC,
                         peak_confirm=RUN_PEAK_CONFIRM,
                         external_roots=((os.path.join(RUN_V1_RESULT_ROOT, "CZM"),)
                                         if RUN_USE_V1_HISTORY else ()),
                         report_hook=_refresh_report)
    v2_sched.set_slots(RUN_PARALLEL)          # 作业槽（VCCT/CZM 共享）
    v2_sched.reset_progress()                 # 进度计数/总时长清零

    # 记录层（批次二）：VCCT/CZM 计算阶段开启批次记录（attempt 明细 + 事件流）
    do_solve = ("vcct" in stages) or ("czm" in stages)
    if do_solve:
        import v2_report_store as _store
        import v2_result_eval as _ev_mod
        _store.configure(RUN_OUT_ROOT)
        _store.new_run(label="stages=" + "+".join(stages),
                       meta={"stages": stages,
                             "specs": [c["spec"] for c in cases],
                             "tol": float(tol),
                             "policy_version": _ev_mod.POLICY_VERSION,
                             "dx": dx})

    if ("vcct" in stages) and ("czm" in stages):
        print("==== [stage] VCCT ⇄ CZM 链式并行（每工况 VCCT→CZM，共享作业槽） ====")
        rc = max(rc, run_pipeline(cases, stacks, all_cases=all_cases))
        v2_vcct.report_summary()
        _ceiling_report(cases)
    elif "vcct" in stages:
        print("==== [stage] VCCT（generate/submit/extract/report） ====")
        rc = max(rc, v2_vcct.run_stage(cases, stacks, RUN_MAT_DIR, record_fail))
        _ceiling_report(cases)
    elif "czm" in stages:
        print("==== [stage] CZM（DCB 迭 Tn → ENF 回填 Tn 迭 Ts） ====")
        rc = max(rc, v2_czm.run_stage(
            [c for c in cases if c["spec"] not in set(RUN_VCCT_ONLY_SPECS)],
            stacks, RUN_MAT_DIR, record_fail, all_cases=all_cases))
    if "report" in stages:
        print("==== [stage] 汇总报告 ====")
        v2_report.build(RUN_OUT_ROOT, all_cases, tol=tol)
    if do_solve:
        _store.batch_end("rc=%s" % rc)
    return rc


def run_pipeline(cases, stacks, all_cases=None):
    """VCCT ⇄ CZM 链式并行：每工况一条链（VCCT → CZM），共享作业槽。

    · 每个工况一个线程，链内串行（VCCT 出 Gc 才能开 CZM）；
    · 真正占用 CPU 的只有"提交求解→提取"段，抢 v2_sched.job_slot 作业槽，
      槽位空出即给下一个待跑作业（可能是别的工况的 VCCT，也可能是 CZM 某轮）
      → VCCT 与 CZM 计算并行、互不空转；
    · ENF 链先等"同组 DCB 链"结束（其 CZM 收敛的 Tn 是 ENF 的输入），
      等待期间不占作业槽（线程在 future.result() 上阻塞，无死锁：
      DCB 链先提交，必定先获得线程与槽位）；
    · dcb_of 用全量工况构建（隔离 V1 后，ENF 的 Tn 由名单内/已收敛的同组 DCB 提供）。
    """
    def key(c):
        return (c["ad_type"], c["interface"], c["moisture"])

    dcb_of = {}
    for c in (all_cases or cases):
        if c["load_type"] == "DCB":
            dcb_of[key(c)] = c
    dcb_fut = {}
    tally = {"ok": 0, "fail": 0}
    tlock = threading.Lock()

    def bump(good):
        with tlock:
            tally["ok" if good else "fail"] += 1

    def chain(case):
        """单工况链：VCCT → (ENF 等同组 DCB 的 CZM 收敛) → CZM。

        A13：内部全捕获异常（traceback 打印 + record_fail + bump(fail)），
        返回 {"ok": bool}——ENF 链据此判断依赖 DCB 是否成功，主线程收割
        Future 只做完成核对，异常不再逃出线程被 executor 吞掉。
        """
        st = {"ok": False, "spec": case["spec"]}
        try:
            rv = v2_vcct.run_case_checked(case, stacks, RUN_MAT_DIR, record_fail)
            good = rv.get("status") in ("done", "skip")
            bump(good)
            # 事件刷新（批次三）：VCCT 完成即回填汇总（与 CZM 收敛钩子同机制）
            v2_czm.fire_report(case)
            if not good:
                return st
            # ★ 仅算 VCCT（RUN_VCCT_ONLY_SPECS）：VCCT 出 Gc 即收链，
            #   不进 CZM（如 AD_C-CU-ENF-WET 缺同组 DCB-WET 测试数据，CZM 缺 Tn）
            if case["spec"] in _vcct_only:
                print("[pipeline] %s：RUN_VCCT_ONLY_SPECS 命中 → 仅算 VCCT，"
                      "跳过 CZM" % case["spec"])
                st["ok"] = True
                return st
            if case["load_type"] == "ENF":
                dep = dcb_fut.get(key(case))
                if dep is not None:
                    dep_res = dep.result()        # DCB 链结果（内部不抛异常）
                    if not (dep_res or {}).get("ok"):
                        record_fail(case["spec"], "CZM-ENF",
                                    "同组 DCB 链未成功（无收敛 Tn），跳过本链 CZM")
                        print("[pipeline] %s：依赖 DCB 失败 → 跳过"
                              % case["spec"])
                        return st
            rc = v2_czm.run_case_checked(case, stacks, RUN_MAT_DIR,
                                         record_fail, dcb_of)
            ok = rc.get("status") in ("converged", "skip")
            bump(ok)
            st["ok"] = ok
        except Exception as e:                    # A13：异常不逃出链线程
            import traceback
            traceback.print_exc()
            try:
                record_fail(case["spec"], "pipeline", "链异常：%r" % e)
            except Exception:
                pass
            bump(False)
        return st

    _vcct_only = set(RUN_VCCT_ONLY_SPECS)
    n_vcct_only = sum(1 for c in cases if c["spec"] in _vcct_only)
    print("[pipeline] %d 个工况链式执行，作业槽 %d × %d 核（VCCT/CZM 共用）"
          % (len(cases), v2_sched.slots(), RUN_CPUS))
    if n_vcct_only:
        print("[pipeline] 其中 %d 个仅算 VCCT（RUN_VCCT_ONLY_SPECS=%s）"
              % (n_vcct_only, RUN_VCCT_ONLY_SPECS))
    v2_sched.set_total("VCCT", len(cases))
    v2_sched.set_total("CZM", len(cases) - n_vcct_only)
    futs = []
    with ThreadPoolExecutor(max_workers=max(1, min(len(cases), 32))) as pool:
        for c in cases:                       # DCB 链先提交（ENF 依赖它们）
            if c["load_type"] == "DCB":
                f = pool.submit(chain, c)
                dcb_fut[key(c)] = f
                futs.append(f)
        for c in cases:
            if c["load_type"] == "ENF":
                futs.append(pool.submit(chain, c))
        # A13：收割全部 Future（含无配对 ENF 的 DCB 链）——chain 内部已兜底，
        # 此处 result() 只核对完成数，防止 tally 漏计后整体返回成功
        results = [f.result() for f in futs]
    n_chain_fail = sum(1 for r in results if not (r or {}).get("ok"))
    print("=" * 70)
    print("[pipeline] 结束：成功 %d / 失败 %d（链核对 fail=%d；"
          "失败已记录 failed.csv，重跑自动续算）"
          % (tally["ok"], tally["fail"], n_chain_fail))
    return 0 if tally["fail"] == 0 and n_chain_fail == 0 else 1


# ---------------------------------------------------------------------------
# selftest：粗网格对真实构建器验证（写临时目录，不污染生产、不碰求解器）
#   ★ 4b/目录重组：仅保留新链路自检——specimen_config 驱动，LC2-AL-DCB
#     最小自检（几何/叠层/材料卡/分段表全部来自配置，构建 VCCT 与 CZM
#     各一张 INP）。旧链路回归已随旧代码一并移入 9_Old（git 忽略）。
# ---------------------------------------------------------------------------
def selftest(dx=0.5):
    scratch = os.path.join(tempfile.gettempdir(), "v2_selftest")
    for d in (RUN_VCCT_CODE, RUN_CZM_CODE):
        if d not in sys.path:
            sys.path.insert(0, d)
    ok = _selftest_config(scratch)
    print("[selftest] %s" % ("ALL PASS" if ok else "FAILED"))
    return 0 if ok else 1


def _selftest_config(scratch):
    """★ 4b 新链路最小自检：LC2-AL-DCB（几何/叠层/材料卡/分段表全走配置）。"""
    _rows, ncases = v2_cases.extract_tests_config(RUN_TEST_DIR, None,
                                                  write_csv=False)
    case = next((c for c in ncases if c["spec"] == "LC2-AL-DCB"), None)
    if case is None:
        print("[selftest] [fail] 新链路：LC2-AL-DCB 不在工况表（cases 表/合成数据缺失？）")
        return False
    ok = True
    # ★ 流水线时序回归：materials 必须在工况表构建期就齐备（_ensure_card 注入
    #   REQUIRED_MATERIALS 依赖它；CZM 换卡先于 make_czm_config，时序不可后补）。
    #   20261124 实跑曾因名单迟到导致 REQUIRED_MATERIALS 仍是旧默认 → 全工况构建失败。
    if not case.get("materials"):
        print("[selftest] [fail] 工况表缺 materials 名单（config_cases 填充缺失？）")
        return False
    if case["materials"] != ["AD", "AL"]:
        print("[selftest] [fail] LC2-AL-DCB materials=%r（期望 ['AD','AL']）"
              % case["materials"])
        ok = False
    card = v2_cases.card_path(case, RUN_MAT_DIR)
    # —— VCCT：几何注入 + 叠层分区 + 材料名单参数化
    import vcct_builder as vb
    vb._MATERIALS = None                     # 材料卡缓存失效（保险，防止跨卡残留）
    vb.configure(project_root=RUN_PROJECT_ROOT, model_root=scratch,
                 example_dir=None, mat_card=card)
    cfg = vb.make_model_config("D-Cu-DCB-Dry-VCCT",
                               _dx_override=0.5, _relax_len=RUN_TIP_LEN)
    v2_cases.apply_case_model(cfg, case)      # 同时填充 case["materials"]
    vb.set_required_materials(case["materials"])
    cfg["name"] = "SELFTEST-" + case["spec"] + "-VCCT"
    inp, meta = vb.build_and_write(cfg, out_dir=scratch)
    with open(inp, "r", encoding="utf-8", errors="replace") as f:
        txt = f.read()
    need = ["*Part", "*Contact Pair", "*Initial Conditions, type=CONTACT",
            "*Debond", "*Fracture Criterion, type=VCCT",
            "*Material, name=AL", "*Material, name=AD"]
    miss = [k for k in need if k not in txt]
    # 几何（geometry 表）：L=140 / 裂尖 x_bond=100 / 加载区 x_load=L-5 / AD 缺口 0.2
    geom_ok = (meta["L"] == 140.0 and meta["x_bond"] == 100.0
               and cfg["x_load"] == 135.0
               and meta["crack_gap_mm"] == 0.2)
    mats_ok = meta["materials"] == ["AD", "AL"]
    relax_ok = (abs(float(cfg["_relax_len"])
                    - float(v2_cases.specimen_config().get_geometry("LC2")["tip_len"]))
                <= 1e-12)                                     # geometry 表 tip_len（人工可改）
    # 分段表按案例几何现算（2026-11-25 规则：胶接段 1:5 / 无胶段 1:10）
    bands_exp = [(0.0, 100.0, 5.0), (100.0, 140.0, 10.0)]
    bands_ok = v2_cases._case_x_bands(
        v2_cases.specimen_config().get_geometry("LC2"), "DCB") == bands_exp
    good = not miss and geom_ok and mats_ok and relax_ok and bands_ok \
        and meta["n_elements"] > 0
    print("[selftest] %s %s（单元 %d | L=%g 裂尖=%g | 材料=%s | relax=%g | 分段表%s）"
          % ("PASS" if good else "FAIL", os.path.basename(inp),
             meta["n_elements"], meta["L"], meta["x_bond"],
             "+".join(meta["materials"]), cfg["_relax_len"],
             "按案例" if bands_ok else "异常"))
    ok = ok and good
    # —— CZM：界面刚度按案例层厚（Kn=E_AD/t=1850/0.2=9250）+ 迭代初值走 czm_init
    import czm_v3_builder as cb
    cb._MATERIALS = None                     # 缓存失效（同 _ensure_card 机制）
    cb.configure(czm_root=scratch, mat_card=card,
                 k_scale=RUN_K_SCALE, k_scale_enf=RUN_K_SCALE_ENF,
                 ks_mode=RUN_KS_MODE)
    cb.set_required_materials(case["materials"])
    ci = case.get("czm_init") or {}   # apply_case_model 已填充 materials
    tn0 = float(ci.get("Tn", RUN_TN_INIT))
    # Gc 用 LC2 胶 A 文献值（[R2] G_IC=0.539 N/mm）作占位（实算取 VCCT 摘要）
    cfg = cb.make_czm_config("dcb", 1, tn0, 1e3, 0.539, dx=0.5,
                             relax=RUN_TIP_LEN, t_ad=case["t_ad"])
    v2_cases.apply_case_model(cfg, case)
    cfg["name"] = "SELFTEST-" + case["spec"] + "-CZM"
    inp, meta = cb.build_and_write(cfg, out_dir=scratch)
    with open(inp, "r", encoding="utf-8", errors="replace") as f:
        txt = f.read()
    need = ["*Part", "*Cohesive Behavior", "*Damage Initiation, criterion=MAXS",
            "*Damage Evolution, type=ENERGY", "BOND_FACE", "CRACK_FACE",
            "*Material, name=AL", "*Material, name=AD"]
    miss = [k for k in need if k not in txt]
    cz = cfg["_czm"]
    kn_exp = 1850.0 / 0.2                       # E_AD/t_ad（geometry 界面层 0.2 mm）
    kn_ok = abs(cz["Kn"] - kn_exp) <= 1e-6 * kn_exp
    if RUN_KS_MODE == "equal_kn":
        ks_ok = abs(cz["Ks"] - cz["Kn"]) <= 1e-6 * max(1.0, abs(cz["Kn"]))
        ks_note = "Ks=Kn（equal_kn）"
    else:
        ks_ok = True
        ks_note = "Ks=G/t"
    tn0_ok = abs(cz["Tn"] - tn0) <= 1e-12       # czm_init 初值进入模型
    geom_ok = (meta["L"] == 140.0 and meta["x_bond"] == 100.0
               and meta["crack_gap_mm"] == 0.2)
    good = not miss and kn_ok and ks_ok and tn0_ok and geom_ok \
        and meta["n_elements"] > 0
    print("[selftest] %s %s（单元 %d | Kn=%.6g（期望 %g）| Tn初值=%g | relax=%.3g，%s）"
          % ("PASS" if good else "FAIL", os.path.basename(inp),
             meta["n_elements"], cz["Kn"], kn_exp, cz["Tn"], cfg["_relax_len"],
             ks_note))
    return ok and good


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def make_parser():
    p = argparse.ArgumentParser(description="V2 整合版：测试抽取→VCCT→CZM→汇总")
    p.add_argument("stage", nargs="?", default=None,
                   help="test | vcct | czm | report | all（缺省=RUN_STAGES）")
    p.add_argument("--cases", default=None, help="规范命名过滤（子串，如 AD_D）")
    p.add_argument("--rounds", type=int, default=None, help="CZM 最大迭代轮次")
    p.add_argument("--tol", type=float, default=None, help="CZM 收敛容差")
    p.add_argument("--dx", type=float, default=None, help="覆盖 x 向单元尺寸 mm")
    p.set_defaults(func=None)
    return p


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    try:                                       # 奇怪控制台编码兜底（不因打印崩溃）
        sys.stdout.reconfigure(errors="replace")
        sys.stderr.reconfigure(errors="replace")
    except Exception:
        pass
    if argv and argv[0] == "selftest":
        _dx = float(argv[1]) if len(argv) > 1 else 0.5
        return selftest(_dx)
    ns = make_parser().parse_args(argv)
    stage = (ns.stage or "").lower()
    # ★ Gc 反演策略全局生效（报表/统计层与迭代器同口径；含单独 report 只读入口）
    import v2_result_eval as _ev_g
    _ev_g.GC_INV = bool(RUN_GC_INV)
    # A13：all 固定为全流程（与文档承诺一致）；preset/缺省才取 RUN_STAGES 预设
    if stage == "all":
        stages = ["test", "vcct", "czm", "report"]
    elif stage in ("", "preset"):
        stages = list(RUN_STAGES)
    elif stage in ("test", "vcct", "czm", "report"):
        stages = [stage]
    else:
        raise SystemExit("未知阶段 %r；可选 test | vcct | czm | report | "
                         "all | preset" % ns.stage)
    if stages == ["report"]:
        # ★ C04：单独 report = 真只读入口（不插 test、不 ensure_cards、
        #   不重抽试验、不读当前 xlsx、不创建求解批次）
        print("=" * 70)
        print("[run] Some 汇总报告（只读重建）| 输出=%s" % RUN_OUT_ROOT)
        print("=" * 70)
        return stage_report_only(tol=ns.tol)
    if "test" not in stages:
        stages = ["test"] + stages            # 工况表始终来自测试抽取（幂等）
    print("=" * 70)
    print("[run] Some 派生流水线 | stages=%s | dx=%s | cpus=%d/作业 parallel=%d %s/作业"
          % (" → ".join(stages), RUN_DX, RUN_CPUS, RUN_PARALLEL, RUN_MEMORY))
    print("[run] 裂尖长度缺省 %.3g mm（实值按 geometry 表 tip_len 逐工况取）"
          "| Ks=Kt %s | 输出=%s" % (RUN_TIP_LEN, RUN_KS_MODE, RUN_OUT_ROOT))
    print("[run] 测试=%s | 材料卡=%s" % (RUN_TEST_DIR, RUN_MAT_DIR))
    print("[run] 模型位移 = 峰值位移均值 × DCB %.2f / ENF %.2f（×1.05 等见 RUN_DISP_FACTOR）"
          " | 未越峰兜底 ×%g（上限 %g mm）"
          % (RUN_DISP_FACTOR_DCB, RUN_DISP_FACTOR_ENF, RUN_DISP_ESCALATE,
             RUN_DISP_ESCALATE_CAP))
    print("=" * 70)
    return stage_all(stages, spec_filter=ns.cases, rounds=ns.rounds,
                     tol=ns.tol, dx=ns.dx)


if __name__ == "__main__":
    sys.exit(main() or 0)
