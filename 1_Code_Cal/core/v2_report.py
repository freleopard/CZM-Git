# -*- coding: utf-8 -*-
r"""V2 整合版 · 汇总层：全工况 VCCT/CZM 结果一览 + 组级标定参数 + Markdown 报告。

只读文件系统（不 import Abaqus 相关模块，目录契约与 v2_vcct / v2_czm 一致）：
  VCCT：<OUT>\VCCT\VCCT-<spec>\run\{VCCT-<spec>_extract_summary.json, VCCT-<spec>.dat}
  CZM ：<OUT>\CZM\CZM-<spec>-R<n>\{meta.json, run\CZM-<spec>-R<n>_{extract_summary.json,.dat}}

输出（<OUT_ROOT> 下）：
  V2_summary.csv   全工况状态表（每行 = 一个规范工况；含轮次/最新轮次/累计求解时长）
  V2_参数.csv      组级标定参数表（每行 = 胶×界面×湿度：GcI/Tn/GcII/Ts 四值一览）
  report\report.md 汇总报告（总览 + 标定参数 + 工况明细 + failed.csv 摘要）

刷新口径（两个入口）：
  build()       全量重扫：单独跑 report 阶段、批次结束（秒级、只读）
    update_case() 工况回填：重评传入全工况集，共享跨进程发布锁，CSV仅为输出。
"""

import csv
import glob
import json
import os
import re
import shutil
import time

import v2_sched

_DONE_MARK = "THE ANALYSIS HAS COMPLETED SUCCESSFULLY"

_SUM_COLS = ["规范命名", "工况", "界面", "湿度", "AD类型", "目标P_Nmm",
             "目标位移_mm",
             "VCCT作业", "VCCT状态", "VCCT_Gc_Nmm", "VCCT_Gc来源",
             "VCCT_峰值P_Nmm", "VCCT_满载", "VCCT_求解时长",
             "CZM轮次数", "CZM_最新轮次", "CZM状态", "CZM_收敛轮次",
             "CZM_标定值_MPa", "CZM_P_Nmm", "CZM_偏差", "CZM_累计求解时长",
             "备注",
             # A03 正式/候选区分（版本化追加，仅加尾部列，下游按列名读取不受影响）：
             # CZM_标定值_MPa 现在只放"正式接受值"（常规/宽判收敛轮），
             # 未收敛的最新试算值进候选列，不再混入正式参数。
             "CZM_候选值_MPa", "CZM_候选轮次", "CZM_候选偏差"]

_GROUP_COLS = ["组", "胶", "界面", "湿度",
               "GcI_Nmm", "Tn_MPa", "Tn状态", "Tn轮次",
               "GcII_Nmm", "Ts_MPa", "Ts状态", "Ts轮次",
               "目标P_DCB", "目标δ_DCB", "目标P_ENF", "目标δ_ENF",
               "累计求解时长", "组状态",
               "Tn候选_MPa", "Ts候选_MPa"]       # 试算值单列，不与正式值混淆


def _load_json(src):
    """src = JSON 文件路径 或 已读出的 bytes 内容（两种调用方式都兼容）。"""
    if isinstance(src, (bytes, bytearray)):
        data = bytes(src)
    else:
        with open(src, "rb") as f:
            data = f.read()
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return json.loads(data.decode(enc))
        except (UnicodeDecodeError, ValueError):
            continue
    return None


def _sta_state(run_dir, job):
    p = os.path.join(run_dir, job + ".sta")
    if not os.path.isfile(p):
        return "not_found"
    with open(p, "r", errors="replace") as f:
        txt = f.read()
    if _DONE_MARK in txt:
        return "completed"
    if "ABORTED" in txt or "ANALYSIS HAS NOT BEEN COMPLETED" in txt:
        return "aborted"
    return "running_or_incomplete"


def _wallclock(run_dir, name):
    """从 run\\<name>.dat 的 JOB TIME SUMMARY 解析 WALLCLOCK TIME（秒）。

    作业没跑完/预处理器就挂时可能没有该行 → None（不计入累计）。
    """
    p = os.path.join(run_dir, name + ".dat")
    if not os.path.isfile(p):
        return None
    try:
        with open(p, "r", errors="replace") as f:
            hits = re.findall(r"WALLCLOCK TIME \(SEC\)\s*=\s*([\d.]+)", f.read())
    except OSError:
        return None
    # dat 里有多个 JOB TIME SUMMARY（pre.exe 一段 + standard 一段），
    # 真实求解耗时是最后一段（max 同值兜底）
    return int(max(float(h) for h in hits)) if hits else None


def _hms(sec):
    if not sec:
        return ""
    sec = int(round(sec))
    return "%d:%02d:%02d" % (sec // 3600, sec % 3600 // 60, sec % 60)


# ---------------------------------------------------------------------------
# VCCT 单工况扫描
# ---------------------------------------------------------------------------
def _scan_vcct(vcct_root, case):
    out = {"VCCT状态": "无结果", "VCCT_Gc_Nmm": "", "VCCT_Gc来源": "",
           "VCCT_峰值P_Nmm": "", "VCCT_满载": "", "VCCT_求解时长": ""}
    job = case["vcct_job"]
    d = os.path.join(vcct_root, job)
    run = os.path.join(d, "run")
    if not os.path.isdir(d):
        return out
    sp = os.path.join(run, job + "_extract_summary.json")
    vs = _load_json(open(sp, "rb").read()) if os.path.isfile(sp) else None
    # A06：统一评价器口径（Gc 有限正数 + 满载明确 True）；
    # 缺满载字段/数值异常 → "待核验"，不再悄悄当有效
    import v2_result_eval as _ev
    valid, reasons = _ev.evaluate_vcct(vs)
    if valid:
        out["VCCT状态"] = "有效"
        out["VCCT_Gc_Nmm"] = "%.6g" % vs["Gc"]
        out["VCCT_Gc来源"] = vs.get("Gc_source", "")
        out["VCCT_峰值P_Nmm"] = "%.6g" % (vs.get("peak_abs_P") or 0.0)
        out["VCCT_满载"] = str(vs.get("reached_full_load"))
    elif vs and vs.get("Gc") is not None:
        # 有 Gc 但未达满载 / 数值异常 / 缺满载字段 → 分类显示
        rl = vs.get("reached_full_load")
        out["VCCT状态"] = "未达满载" if rl is False else "待核验"
        out["VCCT_Gc_Nmm"] = ("%.6g" % vs["Gc"])
        out["VCCT_Gc来源"] = vs.get("Gc_source", "")
        out["VCCT_峰值P_Nmm"] = "%.6g" % (vs.get("peak_abs_P") or 0.0)
        out["VCCT_满载"] = str(rl)
    else:
        sta = _sta_state(run, job)
        if sta == "running_or_incomplete":
            out["VCCT状态"] = "进行中"
        elif sta == "not_found" and os.path.isfile(os.path.join(run, job + ".dat")):
            out["VCCT状态"] = "计算中"
        elif sta == "aborted":
            out["VCCT状态"] = "失败"
    out["VCCT_求解时长"] = _hms(_wallclock(run, job))
    return out


# ---------------------------------------------------------------------------
# CZM 单工况扫描（全部轮次；A03：判定收敛到统一评价器，正式/候选分列）
# ---------------------------------------------------------------------------
def _scan_czm(czm_root, case, tol, tn_ref=None, lefm_cap=None, cur_bands=None,
              expected_gc=None):
    base = case["czm_base"]
    target = case["target_P"]
    mode = "dcb" if case["load_type"] == "DCB" else "enf"
    import v2_result_eval as _ev
    rounds = []
    for d in glob.glob(os.path.join(czm_root, base + "-R*")):
        name = os.path.basename(d)
        m = re.match("^" + re.escape(base) + r"-R(\d+)$", name)
        if not m:
            continue
        run = os.path.join(d, "run")
        meta = _load_json(open(os.path.join(d, "meta.json"), "rb").read()) \
            if os.path.isfile(os.path.join(d, "meta.json")) else None
        sp = os.path.join(run, name + "_extract_summary.json")
        summ = _load_json(open(sp, "rb").read()) if os.path.isfile(sp) else None
        rounds.append({"rnd": int(m.group(1)), "sta": _sta_state(run, name),
                       "meta": meta, "summary": summ,
                       "sec": _wallclock(run, name)})
    # A10 修复：按轮号数值排序（原 glob 字符串排序下 R10 排在 R2 前，
    # rounds[-1] 作为"最新轮"会取错；超过 9 轮即触发）
    rounds.sort(key=lambda r: r["rnd"])
    empty = {"CZM状态": "未开始", "CZM轮次数": 0, "CZM_最新轮次": "",
             "CZM_收敛轮次": "", "CZM_标定值_MPa": "", "CZM_P_Nmm": "",
             "CZM_偏差": "", "CZM_累计求解时长": "",
             "CZM_候选值_MPa": "", "CZM_候选轮次": "", "CZM_候选偏差": ""}
    if not rounds:
        return empty
    out = {"CZM轮次数": len(rounds), "CZM_最新轮次": "R%d" % rounds[-1]["rnd"],
           "CZM_累计求解时长": _hms(sum(r["sec"] or 0 for r in rounds))}
    # A03：与 v2_czm.read_converged / 逐轮 CSV / 迭代统计同一评价器
    evals = [_ev.evaluate_czm_round(r, mode, target, tol=tol, tn_ref=tn_ref,
                                    lefm_cap=lefm_cap, cur_bands=cur_bands,
                                    expected_gc=expected_gc)
             for r in rounds]
    pick = _ev.select_result([e for e in evals if e["mesh_ok"] is True])
    if pick is not None:
        wide = pick["acceptance"] == _ev.ACC_WIDE
        out["CZM状态"] = "已收敛(宽判)" if wide else "已收敛"
        out["CZM_收敛轮次"] = "R%d" % pick["rnd"]
        out["CZM_标定值_MPa"] = "%.6g" % pick["T"]      # 正式接受值（唯一来源）
        out["_tn_full"] = pick["T"]   # 全精度正式值（_scan_rows 用作 ENF 依赖核对基准后丢弃）
        out["CZM_P_Nmm"] = "%.6g" % pick["P"]
        out["CZM_偏差"] = "%.2f%%" % (pick["dev"] * 100)
        notes = []
        if wide:
            notes.append("R%d 求解未完成（增量上限等），但峰值已越过且偏差达标"
                         "→ 宽判收敛" % pick["rnd"])
        cand = next((e for e in reversed(evals)
                     if e["acceptance"] == _ev.ACC_CANDIDATE), None)
        if cand is not None:
            out["CZM_候选值_MPa"] = "%.6g" % cand["T"]
            out["CZM_候选轮次"] = "R%d" % cand["rnd"]
            out["CZM_候选偏差"] = "%.2f%%" % (cand["dev"] * 100) \
                if cand["dev"] is not None else ""
            notes.append("存在未达判据的最新试算 R%d（候选值不进入正式交付）"
                         % cand["rnd"])
        if any(e["mesh_ok"] is False for e in evals):
            notes.append("部分轮次网格与当前分段表不一致")
        if any(_ev.R_CAP_REJECT in e["reasons"] for e in evals):
            notes.append("部分轮次 P 超 LEFM 护栏（伪响应）")
        out["备注"] = "；".join(notes)
        return out
    # 未收敛：报最新轮次实况；候选值=最新有效试算
    r = rounds[-1]
    e_last = evals[-1]
    cand = next((e for e in reversed(evals)
                 if e["acceptance"] == _ev.ACC_CANDIDATE), None)
    if cand is not None:
        out["CZM_候选值_MPa"] = "%.6g" % cand["T"]
        out["CZM_候选轮次"] = "R%d" % cand["rnd"]
        out["CZM_候选偏差"] = "%.2f%%" % (cand["dev"] * 100) \
            if cand["dev"] is not None else ""
    if r["sta"] == "running_or_incomplete":
        out["CZM状态"] = "进行中(R%d)" % r["rnd"]
    elif r["sta"] == "not_found":
        out["CZM状态"] = "提交未起算(R%d)" % r["rnd"]
    elif r["sta"] == "aborted":
        out["CZM状态"] = "求解失败(R%d)" % r["rnd"]
    else:                                # completed 但未达收敛判据
        out["CZM状态"] = "未收敛(R%d)" % r["rnd"]
    # 拒绝原因显式呈现（依赖不一致/护栏/网格），不静默吞掉
    if e_last["acceptance"] in (_ev.ACC_REJECTED, _ev.ACC_CANDIDATE):
        notes = []
        if _ev.R_TN_MISMATCH in e_last["reasons"]:
            notes.append("Tn 与当前 DCB 正式值不一致（依赖过期）")
        if _ev.R_TN_MISSING in e_last["reasons"]:
            notes.append("轮次缺/非有限 Tn（依赖不可核）")
        if _ev.R_TN_UNVERIFIED in e_last["reasons"]:
            notes.append("无同组 DCB 正式接受值可核对（依赖缺失，待核验）")
        if _ev.R_CAP_REJECT in e_last["reasons"]:
            notes.append("P 超 LEFM 护栏上限（伪响应）")
        if _ev.R_MESH_MISMATCH in e_last["reasons"]:
            notes.append("网格与当前分段表不一致")
        if _ev.R_MESH_PENDING in e_last["reasons"]:
            notes.append("网格信息缺失待核验")
        if "gc_stale_or_missing" in e_last["reasons"]:
            notes.append("Gc 来源过期或缺失（依赖待核验）")
        if notes:
            out["备注"] = "；".join(notes) if not out.get("备注") \
                else out["备注"] + "；" + "；".join(notes)
    return out


# ---------------------------------------------------------------------------
# 行组装与三种输出
# ---------------------------------------------------------------------------
def _scan_row(out_root, case, tol, tn_ref=None):
    row = {k: "" for k in _SUM_COLS}
    row.update({"规范命名": case["spec"], "工况": case["load_type"],
                "界面": case["interface"], "湿度": case["moisture"],
                "AD类型": case["ad_type"], "目标P_Nmm": "%.6g" % case["target_P"],
                "目标位移_mm": "%.6g" % case["target_disp"],
                "VCCT作业": case["vcct_job"]})
    vcct_root = os.path.join(out_root, "VCCT")
    row.update(_scan_vcct(vcct_root, case))
    # ENF 护栏上限与网格上下文（与 v2_czm 同口径）
    job = case["vcct_job"]
    sp = os.path.join(vcct_root, job, "run", job + "_extract_summary.json")
    vs = _load_json(open(sp, "rb").read()) if os.path.isfile(sp) else None
    lefm_cap = (vs or {}).get("peak_abs_P") if vs else None
    import v2_cases as _vc
    # 网格一致性比对源必须与批次迭代（v2_czm）同源：新链路（case 含 case_id）
    # 按案例几何现算，旧链路回落静态 X_BANDS。曾误用 get_x_bands 直查静态表，
    # 新链路几何（如 LC1 L=240）与 100 mm 历史表永远不一致 → 报表全部误判
    # "网格不一致"（批次内判定不受影响，仅报表口径错，2026-11-24 修复）。
    bands = _vc.get_case_x_bands(case, solver="CZM")
    cur_bands = [list(b) for b in bands] if bands else None
    try:
        import v2_report_store as store
        rid = store.current_run() or store.latest_run()
        manifest = _load_json(open(os.path.join(out_root, "report", "记录", rid,
                                               "批次清单.json"), "rb").read()) if rid else {}
        if (manifest or {}).get("dx"):
            cur_bands = None
    except (OSError, TypeError):
        pass
    import v2_result_eval as ev
    gc_expected = vs["Gc"] if ev.evaluate_vcct(vs)[0] else float("nan")
    row.update(_scan_czm(os.path.join(out_root, "CZM"), case, tol,
                         tn_ref=tn_ref, lefm_cap=lefm_cap,
                         cur_bands=cur_bands, expected_gc=gc_expected))
    # C02：组参数与 Gc 来源绑定——选中 CZM 轮实际使用的 Gc 与当前 VCCT 摘要
    # 比对；不一致说明组参数拼接过期（当前 Gc + 历史 T），显式标注待核验。
    # ★ GC_INV 策略下 Gc 是 CZM 反演变量（初值=VCCT），不一致为预期行为，
    #   改为信息性标注（初值溯源），不作"待核验"。
    gc_cur = (vs or {}).get("Gc") if vs else None
    rnd_txt = row.get("CZM_收敛轮次")
    if gc_cur and rnd_txt and rnd_txt.startswith("R"):
        try:
            mp = os.path.join(out_root, "CZM",
                              case["czm_base"] + "-" + rnd_txt, "meta.json")
            meta = _load_json(open(mp, "rb").read())
            gc_used = float((meta.get("czm") or {}).get("Gc"))
            if abs(gc_used - float(gc_cur)) > 1e-6 * max(1.0, abs(float(gc_cur))):
                if getattr(ev, "GC_INV", False):
                    note = ("选中轮 %s 使用 Gc=%.6g（CZM 能量反演值，初值 "
                            "VCCT=%.6g）" % (rnd_txt, gc_used, float(gc_cur)))
                else:
                    note = ("选中轮 %s 使用 Gc=%.6g，与当前 VCCT Gc=%.6g 不一致"
                            "（组参数来源过期，待核验）" % (rnd_txt, gc_used,
                                                           float(gc_cur)))
                row["备注"] = (row.get("备注") + "；" + note) \
                    if row.get("备注") else note
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    return row


def _scan_rows(out_root, cases, tol):
    """全工况扫描：DCB 先行（其正式 Tn 作为同组 ENF 的依赖校核输入）。

    A03/A04：ENF 行的判定携带 tn_ref（同组 DCB 正式值），依赖不一致时
    不再显示"已收敛"，与其他视图口径一致。
    """
    tn_by_group = {}
    rows = []
    for c in sorted(cases, key=lambda c: 0 if c["load_type"] == "DCB" else 1):
        key = (c["ad_type"], c["interface"], c["moisture"])
        row = _scan_row(out_root, c, tol, tn_ref=tn_by_group.get(key))
        if c["load_type"] == "DCB" and row.get("CZM_标定值_MPa"):
            # 全精度 Tn 作为同组 ENF 依赖核对基准：显示值 %.6g 的舍入（相对
            # 误差 ~5e-6）在 1e-6 容差下与 ENF meta 全精度比对会假性
            # "依赖过期"（历史批次实测发现的误触发已修复）
            try:
                tn_by_group[key] = float(row.pop("_tn_full"))
            except (KeyError, TypeError, ValueError):
                try:
                    tn_by_group[key] = float(row["CZM_标定值_MPa"])
                except ValueError:
                    pass
        row.pop("_tn_full", None)      # 私有键不得进入 CSV/兼容产物
        rows.append(row)
    rows.sort(key=lambda r: r.get("规范命名") or "")
    return rows


def _read_fails(out_root):
    """失败清单 = failed.csv（正式记录）+ 记录层 fail_csv_pending 事件（补写）。

    B01 补写通道：failed.csv 被占用未发布的失败，运行时已写入事件流
    （事件.jsonl），报告聚合时合并呈现并标注来源，不依赖单一 CSV。
    """
    fp = os.path.join(out_root, "failed.csv")
    fails = []
    if os.path.isfile(fp):
        with open(fp, "r", encoding="utf-8-sig") as f:
            fails = [r for r in csv.DictReader(f)]
    pending = []
    try:
        import v2_report_store as _store
        rid = _store.current_run() or _store.latest_run()
        if rid:
            for e in _store.read_events(rid):
                if e.get("type") != "fail_csv_pending":
                    continue
                pl = e.get("payload") or {}
                pending.append({"时间": e.get("t"),
                                "规范命名": e.get("spec"),
                                "阶段": pl.get("stage") or "",
                                "原因": "[事件补写] %s" % (pl.get("reason") or ""),
                                "来源": rid})
    except Exception:
        pass
    seen = {(r.get("规范命名"), r.get("阶段"), r.get("原因")) for r in fails}
    for r in pending:
        if (r["规范命名"], r["阶段"], r["原因"]) not in seen:
            fails.append(r)
    return fails


def _read_rows(out_root):
    """读现有 V2_summary.csv；不存在/列不一致 → None。"""
    p = os.path.join(out_root, "V2_summary.csv")
    if not os.path.isfile(p):
        return None
    with open(p, "r", encoding="utf-8-sig") as f:
        rd = csv.DictReader(f)
        if rd.fieldnames != _SUM_COLS:
            return None
        return [r for r in rd]


def _group_rows(rows):
    """行级（每工况）→ 组级（每 胶×界面×湿度：GcI/Tn/GcII/Ts 四值）。"""
    groups = {}
    for r in rows:
        g = groups.setdefault((r["AD类型"], r["界面"], r["湿度"]), {})
        g[r["工况"]] = r
    out = []
    for (ad, iface, moist) in sorted(groups):
        g = groups[(ad, iface, moist)]
        dcb, enf = g.get("DCB"), g.get("ENF")

        def _c(r, col):
            return r.get(col, "") if r else ""

        group_state = []
        sec = 0
        for r in (dcb, enf):
            if not r:
                continue
            group_state.append("%s=%s" % (r["工况"], r["CZM状态"]))
            for col in ("VCCT_求解时长", "CZM_累计求解时长"):
                m = re.match(r"(\d+):(\d+):(\d+)", _c(r, col))
                if m:
                    sec += int(m.group(1)) * 3600 + int(m.group(2)) * 60 \
                        + int(m.group(3))
        def _state(r):
            return r["CZM状态"] if r else "-"
        def _rnd(r):
            return (r["CZM_收敛轮次"] or r["CZM_最新轮次"]) if r else ""
        out.append({
            "组": "%s-%s-%s" % (ad, iface, moist),
            "胶": ad, "界面": iface, "湿度": moist,
            "GcI_Nmm": _c(dcb, "VCCT_Gc_Nmm"),
            "Tn_MPa": _c(dcb, "CZM_标定值_MPa"),
            "Tn状态": _state(dcb), "Tn轮次": _rnd(dcb),
            "GcII_Nmm": _c(enf, "VCCT_Gc_Nmm"),
            "Ts_MPa": _c(enf, "CZM_标定值_MPa"),
            "Ts状态": _state(enf), "Ts轮次": _rnd(enf),
            "目标P_DCB": _c(dcb, "目标P_Nmm"), "目标δ_DCB": _c(dcb, "目标位移_mm"),
            "目标P_ENF": _c(enf, "目标P_Nmm"), "目标δ_ENF": _c(enf, "目标位移_mm"),
            "累计求解时长": _hms(sec),
            "组状态": "；".join(group_state) if group_state else "-",
            "Tn候选_MPa": _c(dcb, "CZM_候选值_MPa"),
            "Ts候选_MPa": _c(enf, "CZM_候选值_MPa"),
        })
    return out


SCHEMA_VERSION = "v2-summary-2"
# ↑ C08 schema 版本：相对 v1 新增了尾部候选列（CZM_候选值_MPa / CZM_候选轮次 /
#   CZM_候选偏差 / Tn候选_MPa / Ts候选_MPa）。下游迁移说明：候选列仅追加在
#   尾部且正式值列语义收紧（CZM_标定值_MPa 只放正式接受轮），按列名读取的
#   消费方不受影响；按固定列数解析的消费方须升级后使用。


def _md_text(out_root, rows, fails, snapshot_id, run_id, tol):
    """从内存报告模型渲染总报告 Markdown（快照与兼容文件共用同一份文本）。"""
    g_rows = _group_rows(rows)
    vcct_ok = sum(1 for r in rows if r["VCCT状态"] == "有效")
    vcct_run = sum(1 for r in rows if r["VCCT状态"] in ("进行中", "计算中"))
    # A03：宽判（已收敛(宽判)）也计入已收敛口径，不再只数精确字符串
    czm_ok = sum(1 for r in rows if str(r["CZM状态"]).startswith("已收敛"))
    czm_wide = sum(1 for r in rows if r["CZM状态"] == "已收敛(宽判)")
    czm_run = sum(1 for r in rows if str(r["CZM状态"]).startswith("进行中"))
    tot = 0
    for r in rows:
        for col in ("VCCT_求解时长", "CZM_累计求解时长"):
            m = re.match(r"(\d+):(\d+):(\d+)", r.get(col) or "")
            if m:
                tot += int(m.group(1)) * 3600 + int(m.group(2)) * 60 \
                    + int(m.group(3))
    md = ["# V2 整合流水线汇总报告（总报告）", "",
          "- 快照标识：%s" % snapshot_id,
          "- 记录批次（run_id）：%s" % (run_id or "-（未启用记录层）"),
          "- 生成时间：%s" % time.strftime("%Y-%m-%d %H:%M:%S"),
          "- 输入口径：收敛判定 = v2_result_eval（%s）；tol=%.0f%%（本次实际"
          "传入值）；试验数据 = test_extract.csv（归档只读）" % (_POLICY_VER, tol * 100),
          "- schema 版本：%s（候选列向后追加，迁移说明见 README/批次清单）"
          % SCHEMA_VERSION,
          "- 工况总数：%d | VCCT 有效 %d（进行中 %d）| CZM 已收敛 %d"
          "（其中宽判 %d，进行中 %d）"
          % (len(rows), vcct_ok, vcct_run, czm_ok, czm_wide, czm_run),
          "- 累计求解时长（已完结算力）：**%s**" % _hms(tot),
          "- 失败记录（failed.csv + 事件补写）：%d 条" % len(fails),
          "",
          "## 正式交付参数（仅正式接受轮进入本表）", "",
          "| 组 | GcI | Tn | Tn状态 | GcII | Ts | Ts状态 | 累计时长 |",
          "|---|---|---|---|---|---|---|---|"]
    for g in g_rows:
        md.append("| %s | %s | %s | %s | %s | %s | %s | %s |" % (
            g["组"], g["GcI_Nmm"], g["Tn_MPa"], g["Tn状态"],
            g["GcII_Nmm"], g["Ts_MPa"], g["Ts状态"], g["累计求解时长"]))
    cand_rows = [g for g in g_rows if g.get("Tn候选_MPa") or g.get("Ts候选_MPa")]
    md += ["", "## 候选值（最新试算，未达判据，不进入正式交付）", ""]
    if cand_rows:
        md += ["| 组 | Tn候选 | Ts候选 |", "|---|---|---|"]
        for g in cand_rows:
            md.append("| %s | %s | %s |" % (g["组"], g.get("Tn候选_MPa", ""),
                                            g.get("Ts候选_MPa", "")))
    else:
        md += ["（无候选值——全部轮次均为正式接受或被拒绝/未开始）"]
    issues = _issues(rows)
    md += ["", "## 待处理问题", ""]
    if issues:
        md += ["- %s" % x for x in issues]
    else:
        md += ["（无）"]
    md += ["", "## 全工况进展", "",
           "| 规范命名 | 工况 | 目标P | VCCT | Gc | VCCT时长 | CZM状态 | "
           "轮次 | 最新轮 | 标定值 | P | 偏差 | CZM时长 |",
           "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        md.append("| %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s |"
                  % (r["规范命名"], r["工况"], r["目标P_Nmm"], r["VCCT状态"],
                     r["VCCT_Gc_Nmm"], r["VCCT_求解时长"], r["CZM状态"],
                     r["CZM轮次数"], r["CZM_最新轮次"], r["CZM_标定值_MPa"],
                     r["CZM_P_Nmm"], r["CZM_偏差"], r["CZM_累计求解时长"]))
    if fails:
        md += ["", "## 失败记录（含事件补写）", "",
               "| 时间 | 规范命名 | 阶段 | 原因 |", "|---|---|---|---|"]
        for r in fails:
            md.append("| %s | %s | %s | %s |" % (r.get("时间"), r.get("规范命名"),
                                                 r.get("阶段"), r.get("原因")))
    md += ["", "## 成本与完整性", "",
           "- CZM 总轮次：%d；最大轮号：%s；每工况轮次详见 V2_summary.csv"
           % (sum(int(r["CZM轮次数"] or 0) for r in rows),
              max((r["CZM_最新轮次"] for r in rows if r["CZM_最新轮次"]),
                  default="-")),
           "- 快照目录：%s（保留最近 %d 份，先提交完整快照再同步兼容文件）"
           % (os.path.relpath(os.path.join(out_root, "report", "快照"),
                              out_root), _SNAP_KEEP),
           "- 记录层：%s" % ("report\\记录\\%s（attempt 明细 + 事件流）" % run_id
                             if run_id else "未启用"),
           "- 导出状态：兼容文件同步状态见 report\\发布状态.json（Excel 占用"
           "只标滞后，解锁后补写，无需重新求解）"]
    return md, g_rows


def _write_outputs(out_root, rows, fails, tol=0.05):
    """C06：先从同一内存报告模型提交完整快照，再同步兼容文件。

    顺序：① 在新快照目录直接生成全部规范产物（V2_summary/参数/report.md，
    不依赖兼容 CSV 先写成功）→ 校验完整 → 原子更新"最新快照"指针；
    ② 兼容文件随后同步——被 Excel 锁住只标同步滞后（发布状态.json），
    解锁后补写，无需重新求解；③ 阶段报告与图表（失败不影响主产物）。
    """
    rep_dir = os.path.join(out_root, "report")
    if not os.path.isdir(rep_dir):
        os.makedirs(rep_dir)
    run_id = _store_run_id()
    snapshot_id = _next_snapshot_id(rep_dir)
    md, g_rows = _md_text(out_root, rows, fails, snapshot_id, run_id, tol)
    snap_ok = _publish_snapshot(out_root, rows, g_rows, md, snapshot_id,
                                run_id, tol)
    if not snap_ok:
        _write_publish_state(rep_dir, snapshot_id, False, {})
        return os.path.join(out_root, "V2_summary.csv")
    # —— 兼容文件（随后同步；锁占用 → 未发布，发布状态标注滞后）——
    csv_path = os.path.join(out_root, "V2_summary.csv")

    def _do_csv(target):
        shutil.copyfile(os.path.join(rep_dir, "快照", snapshot_id, "V2_summary.csv"), target)

    ok_csv = v2_sched.safe_write(csv_path, _do_csv)
    gpath = os.path.join(out_root, "V2_参数.csv")

    def _do_group(target):
        shutil.copyfile(os.path.join(rep_dir, "快照", snapshot_id, "V2_参数.csv"), target)

    ok_group = v2_sched.safe_write(gpath, _do_group)
    md_path = os.path.join(rep_dir, "report.md")

    def _do_md(target):
        shutil.copyfile(os.path.join(rep_dir, "快照", snapshot_id, "report.md"), target)

    ok_md = v2_sched.safe_write(md_path, _do_md)
    for p, ok in ((csv_path, ok_csv), (gpath, ok_group), (md_path, ok_md)):
        if ok:
            print("[report] %s" % p)
        else:
            print("[report] 未发布（保留上份）：%s" % p)
    _write_publish_state(rep_dir, snapshot_id, snap_ok,
                         {"V2_summary.csv": ok_csv,
                          "V2_参数.csv": ok_group, "report.md": ok_md})
    # —— 批次三：阶段报告 ×3 + 图表（失败不影响主产物发布）——
    _stage_reports(out_root, rows, fails, g_rows)
    _charts(out_root, rows)
    return csv_path


# ---------------------------------------------------------------------------
# 批次三：快照发布 / 阶段报告 / 待处理问题 / 图表
# ---------------------------------------------------------------------------
_SNAP_KEEP = 10            # 快照保留份数（超出按时间删最旧）


def _store_run_id():
    """记录层当前/最新 run_id（未启用返回 None）。"""
    try:
        import v2_report_store as _store
        return _store.current_run() or _store.latest_run()
    except Exception:
        return None


_POLICY_VER = None
try:
    import v2_result_eval as _ev_mod
    _POLICY_VER = _ev_mod.POLICY_VERSION
except Exception:
    _ev_mod = None
_TOL_PCT = 5               # 与 run_v2.RUN_TOL 默认一致（仅展示用，判定以传入 tol 为准）


def _issues(rows, export_fails=None):
    """待处理问题清单（重规划 §8 / C08）：覆盖失败、未收敛、未满载、
    缺依赖、网格待核验、进行中与导出失败；历史失败事件（failed.csv）与
    当前未解决问题分开（前者在失败记录表展示）。"""
    out = []
    for r in rows:
        spec = r.get("规范命名") or ""
        st_vc = r.get("VCCT状态") or ""
        if st_vc in ("待核验", "失败", "未达满载"):
            out.append("%s：VCCT %s（Gc=%s，满载=%s）"
                       % (spec, st_vc, r.get("VCCT_Gc_Nmm") or "-",
                          r.get("VCCT_满载") or "-"))
        cz = str(r.get("CZM状态") or "")
        if cz.startswith(("求解失败", "未收敛", "提交未起算")):
            out.append("%s：CZM %s（最新轮 %s，偏差 %s）"
                       % (spec, cz, r.get("CZM_最新轮次") or "-",
                          r.get("CZM_偏差") or "-"))
        note = r.get("备注") or ""
        if any(k in note for k in ("Tn 与当前", "依赖", "护栏", "待核验",
                                   "Gc 与选中轮", "网格")):
            out.append("%s：%s" % (spec, note))
        if cz.startswith("进行中"):
            out.append("%s：CZM %s（最新轮 %s）"
                       % (spec, cz, r.get("CZM_最新轮次") or "-"))
    for spec, path, err in (export_fails or []):
        out.append("%s：导出失败 %s（%s）——解除占用后补写，无需重算"
                   % (spec, path, err))
    return out


def _next_snapshot_id(rep_dir):
    """C06：唯一快照 ID（秒级时间 + 进程内计数 + 随机分量；同秒不冲突，
    已存在目录绝不覆盖）。"""
    import uuid
    for _ in range(100):
        sid = "SNAP-%s-%04d-%s" % (time.strftime("%Y%m%d-%H%M%S"),
                                   os.getpid() % 10000, uuid.uuid4().hex[:6])
        if not os.path.isdir(os.path.join(rep_dir, "快照", sid)):
            return sid
    raise RuntimeError("快照 ID 生成失败（重试耗尽）")


def _write_publish_state(rep_dir, snapshot_id, snap_ok, compat):
    """发布状态.json（可变）：当前已提交快照 + 兼容路径同步状态（C06）。"""
    committed = snapshot_id
    if not snap_ok:
        try:
            with open(os.path.join(rep_dir, "最新快照.txt"), encoding="utf-8") as f:
                committed = f.read().strip()
        except OSError:
            committed = None
    st = {"current_snapshot": committed,
          "attempted_snapshot": snapshot_id,
          "snapshot_ok": bool(snap_ok),
          "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
          "compat_sync": {k: ("已发布" if v else "未发布（被占用，滞后；"
                                              "解锁后补写即可，无需重算）")
                          for k, v in (compat or {}).items()}}
    st["compat_snapshot"] = {k: (committed if v else None) for k, v in compat.items()}

    def _do(target):
        with open(target, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=2)

    v2_sched.safe_write(os.path.join(rep_dir, "发布状态.json"), _do)


def _publish_snapshot(out_root, rows, g_rows, md, snapshot_id, run_id, tol):
    """C06 快照发布事务：从同一内存报告模型直接生成全部规范产物到
    report\\快照\\<snapshot_id>\\，写 manifest（hash）→ 校验完整 →
    原子更新"最新快照.txt"指针。任一步失败：保留上一完整快照，指针不动，
    返回 False；已提交快照内容不可覆盖。"""
    rep_dir = os.path.join(out_root, "report")
    snap_dir = os.path.join(rep_dir, "快照", snapshot_id)
    try:
        os.makedirs(snap_dir)                 # 不 exist_ok：目录已存在 → 失败（不覆盖）
    except OSError as e:
        print("[report] [warn] 快照目录创建失败（不覆盖已存在快照）：%r" % e)
        return False
    import hashlib
    artifacts = {}

    def _emit(name, writer):
        target = os.path.join(snap_dir, name)
        tmp = target + ".tmp"
        with open(tmp, "w", newline="", encoding="utf-8-sig") as f:
            writer(f)
        os.replace(tmp, target)
        h = hashlib.sha256()
        with open(target, "rb") as f:
            h.update(f.read())
        artifacts[name] = {"sha256": h.hexdigest()[:16],
                           "bytes": os.path.getsize(target)}

    try:
        def _do_csv(f):
            w = csv.DictWriter(f, fieldnames=_SUM_COLS)
            w.writeheader()
            for r in rows:
                w.writerow(r)

        _emit("V2_summary.csv", _do_csv)

        def _do_group(f):
            w = csv.DictWriter(f, fieldnames=_GROUP_COLS)
            w.writeheader()
            for r in g_rows:
                w.writerow(r)

        _emit("V2_参数.csv", _do_group)

        def _do_md(f):
            f.write("\n".join(md) + "\n")

        _emit("report.md", _do_md)
    except Exception as e:
        # 生成失败：快照不完整 → 指针保持上一完整快照；目录留作故障证据
        print("[report] [warn] 快照产物生成失败（指针不变，保留上一完整快照）：%r" % e)
        return False
    manifest = {"snapshot_id": snapshot_id, "run_id": run_id,
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "schema_version": SCHEMA_VERSION,
                "tol": tol,
                "policy_version": _POLICY_VER,
                "rows": len(rows),
                "vcct_ok": sum(1 for r in rows if r["VCCT状态"] == "有效"),
                "czm_ok": sum(1 for r in rows
                              if str(r["CZM状态"]).startswith("已收敛")),
                "artifacts": artifacts}
    # —— 完整性校验：三个规范产物齐备才允许提交
    complete = all(n in artifacts for n in
                   ("V2_summary.csv", "V2_参数.csv", "report.md"))
    manifest["complete"] = complete
    try:
        with open(os.path.join(snap_dir, "发布状态.json"), "w",
                  encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
    except OSError as e:
        print("[report] [warn] 快照 manifest 写入失败（指针不变）：%r" % e)
        return False
    if not complete:
        print("[report] [warn] 快照不完整（%s）→ 指针保持上一完整快照" % snapshot_id)
        return False
    # —— 校验通过：原子更新指针（失败保留上一指针）
    if not v2_sched.safe_write(os.path.join(rep_dir, "最新快照.txt"),
                               lambda t: open(t, "w", encoding="utf-8")
                               .write(snapshot_id + "\n")):
        print("[report] [warn] 快照指针更新失败（上一快照仍为当前）：%s"
              % snapshot_id)
        return False
    # —— 裁剪：按创建时间排序，只删"已提交且非当前引用"的最旧快照
    #   （C06：不删当前引用；ID 含随机后缀，不能按名字排序）
    snaps = [d for d in glob.glob(os.path.join(rep_dir, "快照", "SNAP-*"))
             if os.path.isdir(d)]
    snaps.sort(key=os.path.getmtime)
    for old in snaps[:-_SNAP_KEEP]:
        if os.path.normpath(old) == os.path.normpath(snap_dir):
            continue
        try:
            shutil.rmtree(old, ignore_errors=True)
        except OSError:
            pass
    print("[report] 快照发布：%s（完整=%s）" % (snapshot_id, complete))
    return True


def _stage_reports(out_root, rows, fails, g_rows):
    """阶段报告 ×3（重规划 §3.1）：试验 / VCCT / CZM，写入 report\\ 目录。"""
    rep_dir = os.path.join(out_root, "report")

    def _md(name, lines):
        path = os.path.join(rep_dir, name)

        def _do(target):
            with open(target, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")

        ok = v2_sched.safe_write(path, _do)
        if ok:
            print("[report] %s" % path)

    now = time.strftime("%Y-%m-%d %H:%M:%S")
    # 试验阶段（只读归档）
    lines = ["# 阶段报告：试验数据（只读归档）", "",
             "- 生成时间：%s；数据来源：test_extract.csv（唯一写入方 = test 阶段）" % now,
             "- 工况数：%d；目标 P 与 δ 详见 test_extract.csv（18 列契约）" % len(rows)]
    _md("阶段报告_试验.md", lines)
    # VCCT 阶段
    lines = ["# 阶段报告：VCCT 稳态能量释放率", "",
             "- 生成时间：%s；有效性 = v2_result_eval.evaluate_vcct"
             "（Gc 有限正数 + 满载明确 True）" % now, "",
             "| 规范命名 | 状态 | Gc_Nmm | 来源 | 峰值P | 满载 | 时长 |",
             "|---|---|---|---|---|---|---|"]
    for r in rows:
        lines.append("| %s | %s | %s | %s | %s | %s | %s |" % (
            r["规范命名"], r["VCCT状态"], r["VCCT_Gc_Nmm"], r["VCCT_Gc来源"],
            r["VCCT_峰值P_Nmm"], r["VCCT_满载"], r["VCCT_求解时长"]))
    n_ok = sum(1 for r in rows if r["VCCT状态"] == "有效")
    lines += ["", "- 有效 %d / %d" % (n_ok, len(rows))]
    _md("阶段报告_VCCT.md", lines)
    # CZM 阶段
    lines = ["# 阶段报告：CZM 参数标定", "",
             "- 生成时间：%s；判定 = 统一评价器（越峰 + 偏差 + 依赖/护栏 + 网格一致性）" % now,
             "", "## 正式交付（已收敛轮）", "",
             "| 组 | GcI | Tn | Tn状态 | GcII | Ts | Ts状态 |", "|---|---|---|---|---|---|---|"]
    for g in g_rows:
        lines.append("| %s | %s | %s | %s | %s | %s | %s |" % (
            g["组"], g["GcI_Nmm"], g["Tn_MPa"], g["Tn状态"],
            g["GcII_Nmm"], g["Ts_MPa"], g["Ts状态"]))
    lines += ["", "## 全工况（含候选值与备注）", "",
              "| 规范命名 | CZM状态 | 收敛轮 | 正式值 | 候选值 | 候选轮 | 偏差 | 备注 |",
              "|---|---|---|---|---|---|---|---|"]
    for r in rows:
        lines.append("| %s | %s | %s | %s | %s | %s | %s | %s |" % (
            r["规范命名"], r["CZM状态"], r.get("CZM_收敛轮次"),
            r.get("CZM_标定值_MPa"), r.get("CZM_候选值_MPa"),
            r.get("CZM_候选轮次"), r.get("CZM_偏差"), (r.get("备注") or "")))
    lines += ["", "## 失败与待处理", ""]
    issues = _issues(rows)
    lines += ["- %s" % x for x in issues] if issues else ["（无）"]
    if fails:
        lines += ["", "| 时间 | 规范命名 | 阶段 | 原因 |", "|---|---|---|---|"]
        for r in fails:
            lines.append("| %s | %s | %s | %s |" % (
                r.get("时间"), r.get("规范命名"), r.get("阶段"), r.get("原因")))
    _md("阶段报告_CZM.md", lines)


def _charts(out_root, rows):
    """P–δ 曲线图（可选 matplotlib；口径 = v2_result_eval.history_curve）。

    C08：
      · 正式结果图绑定"选中轮次"（V2_summary 的 CZM_收敛轮次 / 选中轮）；
        无选中轮 → 归入"最新候选/失败图"另列命名（<spec>_最新.png）；
      · 图按历史文件指纹（路径+size+mtime）缓存：未变化跳过重绘；
      · 缺库/中文字体问题写入 report\\图\\图表状态.json 并打印，不再静默。
    """
    st = {"updated": time.strftime("%Y-%m-%d %H:%M:%S"), "notes": [],
          "rendered": [], "cached": [], "formal": [], "latest": []}
    if _ev_mod is None:
        st["notes"].append("v2_result_eval 不可用 → 未出图")
        _write_chart_state(fig_dir_path(out_root), st, rows)
        return
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception as e:
        st["notes"].append("matplotlib 缺失（%s）→ 未出图；报告数据不受影响" % e)
        _write_chart_state(fig_dir_path(out_root), st, rows)
        return
    # 中文字体检测（一次记录，不刷屏）
    try:
        if not any(f in matplotlib.rcParams.get("font.sans-serif", [])
                   for f in ("Microsoft YaHei", "SimHei")):
            st["notes"].append("未配置中文字体，坐标轴中文可能显示为方块"
                               "（设 matplotlib font.sans-serif 含 Microsoft YaHei）")
        matplotlib.rcParams["font.sans-serif"] = \
            ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
        matplotlib.rcParams["axes.unicode_minus"] = False
    except Exception:
        pass
    czm_root = os.path.join(out_root, "CZM")
    fig_dir = fig_dir_path(out_root)
    os.makedirs(fig_dir, exist_ok=True)
    cache = _load_chart_cache(fig_dir)
    n = 0
    for r in rows:
        spec = r.get("规范命名") or ""
        base = "CZM-" + spec
        mode = "dcb" if r.get("工况") == "DCB" else "enf"
        # 选中轮次绑定（C08）：优先 CSV 行记录的收敛/选中轮
        want = None
        msel = re.match(r"R(\d+)", r.get("CZM_收敛轮次") or r.get("CZM_选中轮次")
                        or "")
        if msel:
            want = int(msel.group(1))
        picks = []                       # [(rnd, hist_path)]
        for d in glob.glob(os.path.join(czm_root, base + "-R*")):
            name = os.path.basename(d)
            m = re.match("^" + re.escape(base) + r"-R(\d+)$", name)
            h = os.path.join(d, "run", name + "_extract_history.csv")
            if m and os.path.isfile(h):
                picks.append((int(m.group(1)), h))
        if not picks:
            continue
        picked = next((p for p in picks if p[0] == want), None)
        latest = max(picks, key=lambda x: x[0])
        if picked is None:
            picked = latest
        formal = (want is not None) and (picked[0] == want)
        if not formal:
            # 无选中轮 → 最新轮作为"候选/失败图"另列（不占用正式图名）
            picked = latest
        # 指纹缓存
        fp = "%s|%d|%d" % (picked[1].replace("\\", "/").lower(),
                           os.path.getsize(picked[1]),
                           int(os.path.getmtime(picked[1])))
        png = os.path.join(fig_dir, "%s.png" % spec) if formal \
            else os.path.join(fig_dir, "%s_最新.png" % spec)
        title_tag = "正式(选中轮 R%d)" % picked[0] if formal \
            else "最新轮 R%d（%s）" % (picked[0],
                                      r.get("CZM状态") or "未接受")
        if cache.get(spec) == fp and os.path.isfile(png):
            st["cached"].append(spec)
            (st["formal"] if formal else st["latest"]).append(spec)
            continue
        pts = _ev_mod.history_curve(picked[1], mode)
        if not pts:
            st["notes"].append("%s：历史曲线为空（%s）" % (spec, picked[1]))
            continue
        try:
            fig, ax = plt.subplots(figsize=(6, 4))
            ax.plot([p[0] for p in pts], [p[1] for p in pts], lw=1.2)
            ax.set_xlabel("位移 δ (mm)")
            ax.set_ylabel("载荷 P (N/mm)")
            ax.set_title("%s（%s）" % (spec, title_tag))
            fig.tight_layout()
            fig.savefig(png, dpi=120)
            plt.close(fig)
            cache[spec] = fp
            n += 1
            st["rendered"].append(spec)
            (st["formal"] if formal else st["latest"]).append(spec)
        except Exception as e:
            plt.close("all")
            st["notes"].append("%s：图表渲染失败（%s）" % (spec, e))
    _save_chart_cache(fig_dir, cache)
    _write_chart_state(fig_dir, st, rows)
    if n:
        print("[report] P–δ 图表 %d 张（缓存跳过 %d）→ %s"
              % (n, len(st["cached"]), fig_dir))


def fig_dir_path(out_root):
    return os.path.join(out_root, "report", "图")


def _load_chart_cache(fig_dir):
    p = os.path.join(fig_dir, "图表缓存.json")
    try:
        if os.path.isfile(p):
            return json.load(open(p, encoding="utf-8"))
    except (OSError, ValueError):
        pass
    return {}


def _save_chart_cache(fig_dir, cache):
    try:
        with open(os.path.join(fig_dir, "图表缓存.json"), "w",
                  encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


def _write_chart_state(fig_dir, st, rows):
    """图表状态.json：正式/候选图归属 + 缺库/字体等明确记录（C08）。"""
    st["selection"] = {r.get("规范命名"): (r.get("CZM_收敛轮次") or
                                           r.get("CZM_选中轮次") or "-")
                       for r in rows}
    try:
        os.makedirs(fig_dir, exist_ok=True)
        with open(os.path.join(fig_dir, "图表状态.json"), "w",
                  encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 两个刷新入口
# ---------------------------------------------------------------------------
def build(out_root, cases, tol=0.05):
    """全量重扫（report 阶段 / 批次结束）：24 个工况逐个扫盘 → 三种产物全重建。"""
    with v2_sched.file_mutex(os.path.join(out_root, "report", ".publish.lock")):
        rows = _scan_rows(out_root, cases, tol)
        return _write_outputs(out_root, rows, _read_fails(out_root), tol=tol)


def update_case(out_root, case, tol=0.05, cases=None):
    """重评完整工况集；缺清单时从归档加载，禁止丢弃其他工况。"""
    # 小规模工况全量重评，兼容 CSV 无论是否滞后均不再参与结果判定。
    if cases:
        return build(out_root, cases, tol)
    import v2_cases
    archive = os.path.join(out_root, "test_extract.csv")
    if os.path.isfile(archive):
        _, all_cases = v2_cases.load_test_extract(archive)
        return build(out_root, all_cases, tol)
    # 不凭单个工况覆盖已有全局报告。
    if os.path.isfile(os.path.join(out_root, "report", "最新快照.txt")):
        raise ValueError("刷新缺少全量 cases 或归档 test_extract.csv")
    return build(out_root, [case], tol)
