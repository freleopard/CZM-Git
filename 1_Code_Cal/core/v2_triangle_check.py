# -*- coding: utf-8 -*-
r"""三角形法核算（只读诊断脚本，可随时重跑；不改任何结果）。

原理：
  · DCB 三角形法（LEFM 精确式）：G_tri = P·δ/(2·b·a)
      a = 加载线到损伤前沿距离 = x_load(95) − CSDMG_x；b=1（N/mm 单位宽度）。
      ratio = G_tri/Gc = "脆性指数"——LEFM 脆性极限下应为 1.0；
      CZM/准脆性响应 < 1，越小说明峰值离 LEFM 上限越远（FPZ 越长、越强度主导）。
  · 能量平衡核对：ALLDMD/(Gc·Δa·b) ≈ 1.0（内聚耗散 vs 输入 Gc×开裂面积），
      Δa = 70 − CSDMG_x（裂尖自 x=70 名义裂尖回退/前扩的净开裂长度）。
  · ENF 天花板预算：P_ceiling ≈ k·√Gc，k 由历史批次标定（【占位：换新体系后需
      用 LC2 的 GcII 与对应 VCCT 峰值重新标定 k】）。
      target/P_ceiling ≥1.0 → LEFM 平台不够（宽判预期）；
      0.93~1.0 → 贴顶；<0.93 → 有望正式收敛。k 随臂刚度/口径略有差异，作筛选用。

用法：python v2_triangle_check.py [结果根]
输出：控制台表格 + <结果根>\三角形核算.csv
"""

import csv
import glob
import json
import math
import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_ROOT = os.path.join(os.path.dirname(PROJECT_ROOT),
                            "1_Code_Cal_Result", "batch")
# 旧体系历史几何（旧命名作业回落用；新命名作业按 specimen_config 现取，见 _geom_for）
X_LOAD_DCB = 95.0    # DCB 加载线位置 mm（旧体系）
X_TIP0 = 70.0        # 名义裂尖（粘接段末端，旧体系）
B = 1.0              # 单位宽度
K_CEILING = 233.5    # ENF LEFM 平台系数（历史批次标定值；
                     # ★【占位】新体系（LC1/LC2）需用新 VCCT 峰值重标定，
                     # 可用 --k 临时覆盖）


def _geom_for(job):
    """作业名 → (x_load_dcb, x_tip0)。

    ★ 4b：新命名（CZM-LC2-AL-DCB-R3 等）按 specimen_config geometry 表
    现取——DCB 加载线 = dcb_load_x、裂尖 = 缺口边界（2026-11-25 缺口驱动
    口径）；ENF 裂尖同规则（x_load 不参与 ENF 核算）。旧命名/配置缺失回落
    历史常量。
    """
    name = job[4:] if job.startswith("CZM-") else job
    base = name.rsplit("-R", 1)[0]
    try:
        import v2_config
        cfg = v2_config.load_config()
        c = cfg.get_case(base)
        g = cfg.get_geometry(c["case_id"])
        L = float(g["total_length"])
        if c["mode"] == "DCB":
            nl, side = g["notch_len_dcb"], g["notch_side_dcb"]
            x_tip = L - float(nl) if side == "right" else float(nl)
            return float(g["dcb_load_x"]), x_tip
        nl, side = g["notch_len_enf"], g["notch_side_enf"]
        x_tip = L - float(nl) if side == "right" else float(nl)
        return None, x_tip
    except Exception:
        return X_LOAD_DCB, X_TIP0


def _load_summary(run_dir, job):
    p = os.path.join(run_dir, "run", job + "_extract_summary.json")
    if not os.path.exists(p):
        return None
    d = json.load(open(p, encoding="utf-8"))
    return d.get("summary") or d


def main():
    import argparse
    p = argparse.ArgumentParser(description="三角形法核算（只读诊断）")
    p.add_argument("root", nargs="?", default=DEFAULT_ROOT, help="结果根")
    p.add_argument("--k", type=float, default=None,
                   help="ENF 天花板系数 K_CEILING 覆盖（新体系重标定前临时用）")
    ns = p.parse_args(sys.argv[1:])
    root = ns.root
    k_ceiling = float(ns.k) if ns.k else K_CEILING
    czm_dir = os.path.join(root, "CZM")
    rows = []
    for run_dir in sorted(glob.glob(os.path.join(czm_dir, "CZM-*-R*")),
                          key=str.lower):
        job = os.path.basename(run_dir)
        if job.endswith("probe"):
            continue
        s = _load_summary(run_dir, job)
        if not s:
            continue
        typ = s.get("type")
        front = s.get("CSDMG_x")
        P, dlt = s.get("P_peak"), s.get("delta_peak")
        gc, alldmd = s.get("Gc"), s.get("ALLDMD")
        if front is None or not P or not dlt or not gc:
            continue
        front = float(front)
        x_load, x_tip0 = _geom_for(job)      # ★ 4b：按作业名对应案例几何
        if typ == "DCB":
            a = x_load - front
            da = x_tip0 - front
            g_tri = P * abs(dlt) / (2.0 * B * a) if a > 0 else None
        else:
            a = None
            da = x_tip0 - front
            # ENF 无 LEFM 精确三角形式；给"平均能量强度"仅作规模参考
            g_tri = P * abs(dlt) / (2.0 * B * da) if da > 0 else None
        ratio = g_tri / gc if g_tri else None
        ebal = alldmd / (gc * da * B) if (alldmd and da > 0) else None
        rows.append({"job": job, "type": typ, "front_x": front,
                     "delta_a": da, "a_load": a, "P_peak": P,
                     "delta_peak": abs(dlt), "Gc": gc,
                     "G_triangle": g_tri, "ratio_tri_over_Gc": ratio,
                     "ALLDMD": alldmd, "energy_balance": ebal})

    print("%-30s %4s %8s %7s %9s %8s %8s %9s %7s" % (
        "job", "type", "front", "Δa", "P_peak", "δ_peak", "Gc",
        "G_tri/Gc", "E_bal"))
    for r in rows:
        print("%-30s %4s %8.2f %7.2f %9.3f %8.4f %8.4f %9.3f %7.3f" % (
            r["job"], r["type"], r["front_x"], r["delta_a"], r["P_peak"],
            r["delta_peak"], r["Gc"], r["ratio_tri_over_Gc"],
            r["energy_balance"] or 0.0))

    # ENF 天花板预算（每工况取最新一轮 Gc；DCB 的 Tn/GcI 不适用此式）
    print("\n== ENF 天花板预算：P_ceiling ≈ %.1f·√Gc（k 由 V4 实测标定，"
          "新体系待重标【占位】%s） =="
          % (k_ceiling, "" if ns.k else "（--k 可临时覆盖）"))
    best = {}
    for r in rows:
        if r["type"] != "ENF":
            continue
        key = r["job"].replace("CZM-", "").rsplit("-R", 1)[0]
        if key not in best or r["job"] > best[key]["job"]:
            best[key] = r
    for key in sorted(best):
        r = best[key]
        p_ceil = k_ceiling * math.sqrt(r["Gc"])
        print("%-22s Gc=%.4f → P_ceiling≈%.1f N/mm" % (key, r["Gc"], p_ceil))

    out = os.path.join(root, "三角形核算.csv")
    if rows:
        with open(out, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
        print("\n[triangle] 明细已写 %s" % out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
