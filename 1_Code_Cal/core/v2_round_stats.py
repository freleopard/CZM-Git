# -*- coding: utf-8 -*-
r"""CZM 每工况迭代统计 CSV（一次性/可随时重跑的独立脚本）。

列（第一行表头）：
  模型代号 | 是否迭代完成 | 最终Tn_MPa | 最终Ts_MPa | 最终Tt_MPa | GcI_Nmm | GcII_Nmm
  | R1偏差 | R1时间 | R2偏差 | R2时间 | ...（按全部工况的最大轮次数动态生成）

口径说明：
  · R<n>偏差 = |P_peak − 目标P| / 目标P（取 run\<name>_extract_summary.json）；
  · R<n>时间 = run\<name>.sta 的「最后编辑时间 − 创建时间」（统计口径，
    不用 dat 的 WALLCLOCK；同号重跑的轮次只计最后一次尝试）；
  · 是否迭代完成：已越峰且偏差≤5% → "是"；其中求解未完成但满足上述两条
    → "是(宽判)"；否则 "否"（最终 Tn/Ts/Tt 取收敛轮，无收敛轮取最后一轮）；
  · Gc：DCB→GcI、ENF→GcII，取自 VCCT 摘要（另一列留空）。

用法：python v2_round_stats.py [输出csv路径]
默认输出：<OUT_ROOT>\CZM_迭代统计.csv
"""

import csv
import glob
import json
import os
import re
import sys

# 路径缺省：计算工程根 = 本模块 core/ 的上级目录（1_Code_Cal）；仓库根为其上级；
# 可被环境变量 CZM_PROJ_ROOT 覆盖
_PROJ_ROOT = os.environ.get(
    "CZM_PROJ_ROOT", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_REPO_ROOT = os.path.dirname(_PROJ_ROOT)
TEST_DIR = os.path.join(_REPO_ROOT, "0_Test")
INFO_XLSX = os.path.join(_REPO_ROOT, "9_Old", "20261105-基础信息.xlsx")   # 旧链路兜底解析用（归档）
OUT_ROOT = os.path.join(_REPO_ROOT, "1_Code_Cal_Result", "batch")

TOL = 0.05          # 收敛容差缺省值（实际值优先取批次清单，见 build）
TOL_ACTIVE = TOL    # 本次统计实际使用的容差（C08：不再固定另一套）
CROSS_RTOL = 0.01   # 越峰判据（与 v2_czm 一致）


def _load_json(path):
    with open(path, "rb") as f:
        data = f.read()
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return json.loads(data.decode(enc))
        except (UnicodeDecodeError, ValueError):
            continue
    return None


def _crossed(summ):
    dp, df = summ.get("delta_peak"), summ.get("delta_final")
    if dp is None or df is None:
        return False
    return abs(dp - df) > CROSS_RTOL * max(abs(df), 1e-6)


def _g(v):
    return "%.6g" % v if isinstance(v, (int, float)) else ""


def _sta_state(sta_path):
    """sta 状态（评价器口径）：completed / aborted / not_found。"""
    if not os.path.isfile(sta_path):
        return "not_found"
    try:
        with open(sta_path, errors="replace") as f:
            txt = f.read()
    except OSError:
        return "not_found"
    return "completed" if "COMPLETED SUCCESSFULLY" in txt else "aborted"


def _dur_min(sta_path):
    """轮次耗时（分钟，1 位小数）= sta 最后编辑时间 − 创建时间；无 sta 返回空。"""
    if not os.path.isfile(sta_path):
        return ""
    sec = os.path.getmtime(sta_path) - os.path.getctime(sta_path)
    return "%.1f" % (max(sec, 0) / 60.0)


def build(out_csv, tol=None):
    """C04/C08：独立统计与报告使用同一归档目标与批次策略。

    · 目标优先归档 test_extract.csv（缺归档 → 打印待核验并回退内存解析，
      仍不写归档；不强制读取当前 xlsx）；
    · tol 优先取最近批次清单（记录层 new_run 注入），缺省回落 TOL 常量；
      不再固定另一套容差。
    """
    import v2_cases
    import v2_result_eval as _ev
    global TOL_ACTIVE
    # 批次策略优先：tol/策略版本取最近批次清单
    tol_eff = tol
    man = {}
    try:
        import v2_report_store as _store
        _store.configure_readonly(OUT_ROOT)
        rid = _store.latest_run()
        if rid:
            man = json.load(open(os.path.join(OUT_ROOT, "report", "记录", rid,
                                              "批次清单.json"), encoding="utf-8"))
            if tol_eff is None and man.get("tol"):
                tol_eff = float(man["tol"])
            print("[stats] 批次 %s：tol=%.0f%%，policy=%s"
                  % (rid, (tol_eff or TOL) * 100,
                     man.get("policy_version") or "-"))
    except Exception as e:
        if tol_eff is None:
            print("[stats] [warn] 批次策略不可读（%r），tol 使用默认 %.0f%%"
                  % (e, TOL * 100))
    TOL_ACTIVE = float(tol_eff if tol_eff is not None else TOL)
    # A12/C04：优先归档工况表；缺归档 → 待核验提示 + 内存解析（不写归档）
    csv_path = os.path.join(OUT_ROOT, "test_extract.csv")
    if os.path.isfile(csv_path):
        try:
            _, cases = v2_cases.load_test_extract(csv_path)
            print("[stats] 只读归档工况表：%s（可运行工况 %d 个）"
                  % (csv_path, len(cases)))
        except Exception as e:
            print("[stats] [warn] 归档工况表不可读（%r）→ 内存解析（不重抽/不写归档）" % e)
            _, cases = v2_cases.extract_tests(TEST_DIR, INFO_XLSX, csv_path,
                                              write_csv=False)
    else:
        print("[stats] [warn] 缺归档工况表 %s（待核验：独立统计使用内存解析，"
              "建议先运行 test 阶段归档）" % csv_path)
        _, cases = v2_cases.extract_tests(TEST_DIR, INFO_XLSX, csv_path,
                                          write_csv=False)
    records, max_rnd = [], 0
    tn_by_group = {}
    # DCB 先行：其收敛 Tn 作为同组 ENF 的依赖校核输入（与报表/主控同口径）
    for case in sorted(cases, key=lambda c: (0 if c["load_type"] == "DCB" else 1,
                                             c["spec"])):
        spec, base = case["spec"], case["czm_base"]
        mode = "dcb" if case["load_type"] == "DCB" else "enf"
        target = float(case["target_P"])
        czm_root = os.path.join(OUT_ROOT, "CZM")
        rounds = []
        for d in sorted(glob.glob(os.path.join(czm_root, base + "-R*")),
                        key=lambda p: int(re.search(r"-R(\d+)$",
                                                    os.path.basename(p)).group(1))
                          if re.search(r"-R(\d+)$", os.path.basename(p)) else 0):
            name = os.path.basename(d)
            m = re.match("^" + re.escape(base) + r"-R(\d+)$", name)
            if not m:
                continue
            run = os.path.join(d, "run")
            meta = _load_json(os.path.join(d, "meta.json")) \
                if os.path.isfile(os.path.join(d, "meta.json")) else None
            summ = _load_json(os.path.join(run, name + "_extract_summary.json")) \
                if os.path.isfile(os.path.join(run, name + "_extract_summary.json")) \
                else None
            sta = os.path.join(run, name + ".sta")
            rounds.append({"rnd": int(m.group(1)), "meta": meta, "summ": summ,
                           "sta": sta})
        rounds.sort(key=lambda r: r["rnd"])
        # A10 修复：动态列范围必须按"实际最大轮号"而非轮次数——轮号有空洞
        # （如 R1/R3，续算跳号、删轮、V1 继承）时，按 len() 生成的表头缺
        # R3 列，DictWriter 遇到 rec 里的 "R3偏差" 键会抛 ValueError。
        max_rnd = max(max_rnd,
                      max((r["rnd"] for r in rounds), default=0))

        # 收敛判定（A03：统一评价器——越峰 + 偏差 + ENF 依赖 Tn + 护栏 + 网格）
        tn_ref = None
        lefm_cap = None
        vs_path = os.path.join(OUT_ROOT, "VCCT", case["vcct_job"], "run",
                               case["vcct_job"] + "_extract_summary.json")
        vs0 = _load_json(vs_path) if os.path.isfile(vs_path) else None
        expected_gc = vs0["Gc"] if _ev.evaluate_vcct(vs0)[0] else float("nan")
        if mode == "enf":
            tn_ref = tn_by_group.get((case["ad_type"], case["interface"],
                                      case["moisture"]))
            vs_path = os.path.join(OUT_ROOT, "VCCT", "VCCT-" + spec, "run",
                                   "VCCT-" + spec + "_extract_summary.json")
            vs0 = _load_json(vs_path) if os.path.isfile(vs_path) else None
            lefm_cap = (vs0 or {}).get("peak_abs_P")
        bands = v2_cases.get_x_bands("CZM", case["load_type"])
        cur_bands = [list(b) for b in bands] if bands else None
        if man.get("dx"):
            cur_bands = None
        evals = []
        for r in rounds:
            scan_r = {"rnd": r["rnd"],
                      "sta": _sta_state(r["sta"]),
                      "meta": r["meta"], "summary": r["summ"], "v1": False}
            evals.append(_ev.evaluate_czm_round(scan_r, mode, target,
                                                tol=TOL_ACTIVE,
                                                tn_ref=tn_ref,
                                                lefm_cap=lefm_cap,
                                                cur_bands=cur_bands,
                                                expected_gc=expected_gc))
        e_pick = _ev.select_result([e for e in evals if e["mesh_ok"] is True])
        pick = None
        if e_pick is not None:
            pick = next((r for r in rounds if r["rnd"] == e_pick["rnd"]), None)
        done = ""
        if pick is not None:
            done = "是" if os.path.isfile(pick["sta"]) \
                and "COMPLETED SUCCESSFULLY" in open(pick["sta"],
                                                    errors="replace").read() \
                else "是(宽判)"
        elif rounds:
            done = "否"
        if mode == "dcb" and e_pick is not None:
            tn_by_group[(case["ad_type"], case["interface"],
                         case["moisture"])] = e_pick["T"]
        src = pick  # 最终参数列只保存接受轮，候选响应留在逐轮偏差列。
        cz = ((src or {}).get("meta") or {}).get("czm") or {}

        # Gc（DCB→GcI / ENF→GcII，来自 VCCT 摘要）
        gci = gcii = ""
        vs = _load_json(os.path.join(OUT_ROOT, "VCCT", "VCCT-" + spec, "run",
                                     "VCCT-" + spec + "_extract_summary.json")) \
            if os.path.isfile(os.path.join(OUT_ROOT, "VCCT", "VCCT-" + spec,
                                           "run", "VCCT-" + spec
                                           + "_extract_summary.json")) else None
        if vs is not None and _ev.evaluate_vcct(vs)[0] and vs.get("Gc"):
            gci, gcii = ("%.6g" % vs["Gc"], "") if mode == "dcb" \
                else ("", "%.6g" % vs["Gc"])

        rec = {"模型代号": base, "是否迭代完成": done,
               "最终Tn_MPa": _g(cz.get("Tn")), "最终Ts_MPa": _g(cz.get("Ts")),
               "最终Tt_MPa": _g(cz.get("Tt")), "GcI_Nmm": gci, "GcII_Nmm": gcii}
        for r in rounds:
            s = r["summ"] or {}
            p = s.get("P_peak")
            dev = "%.2f%%" % (abs(p - target) / target * 100) if p else ""
            rec["R%d偏差" % r["rnd"]] = dev
            rec["R%d时间" % r["rnd"]] = _dur_min(r["sta"])
        records.append(rec)

    cols = ["模型代号", "是否迭代完成", "最终Tn_MPa", "最终Ts_MPa", "最终Tt_MPa",
            "GcI_Nmm", "GcII_Nmm"]
    for i in range(1, max_rnd + 1):
        cols += ["R%d偏差" % i, "R%d时间" % i]
    for rec in records:                       # 统一列序（缺的补空）
        for c in cols:
            rec.setdefault(c, "")

    import v2_sched

    def _do(target):
        with open(target, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            for rec in records:
                w.writerow(rec)

    ok = v2_sched.safe_write(out_csv, _do)
    if ok:
        print("[stats] %d 个工况（最大 %d 轮）→ %s" % (len(records), max_rnd, out_csv))
    else:
        print("[stats] 未发布（保留上份）：%s" % out_csv)
    return out_csv


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else \
        os.path.join(OUT_ROOT, "CZM_迭代统计.csv")
    build(out)
