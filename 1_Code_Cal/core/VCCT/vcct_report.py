# -*- coding: utf-8 -*-
"""阶段 1 汇总（普通 Python 运行）：Gc 单点峰值法结果合并输出 + 载荷自洽校核。

输入：2_Code_Result/VCCT/<job>/run/<job>_extract_summary.json（逐工况提取产物）
输出：2_Code_Result/VCCT/Gc_summary.csv   ← 两工况合并的最终输出表（上级目录）
      2_Code_Result/VCCT/report/report.json + report.md

方法（CZM 参数拟合流程 §3）：
  Gc = 力控制加载至实测三曲线峰值均值时，峰值载荷帧裂尖能量释放率场
       沿绑定前沿的 max（ENRRT 优先，内置场全零时手工闭合积分兜底并标注），
       同时记录沿界面位置并校核落在前沿 x = 70-3dx ±1 单元内；
  加载单调性检查（非单调时同时记录最大|δ|帧 G）；ENF 的 GI/GII 比值仅记录。
  原"R 曲线平台"方案已删除（试验无 a 记录）。
"""

import glob
import json
import os
import sys
import time

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 输出根目录（不写死路径；由主控脚本 run_vcct.py 的 cmd_report 传入
# vcct_builder.MODEL_ROOT，路径统一在 run_vcct.py 维护）
_MODEL_ROOT = None
_CASES = {}      # 工况登记（cmd_report 传入 vcct_builder.TEST_CASES），可选


def _load_json(path):
    """读 JSON（显式编码）。

    提取摘要含中文 note，由 abaqus python 以 UTF-8 写出；不能依赖本机
    locale 默认编码（曾出现 cp1252 解码 0x8d 报 UnicodeDecodeError）。
    兼容历史文件被误写成 gb18030 的情况。
    """
    with open(path, "rb") as f:
        data = f.read()
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return json.loads(data.decode(enc))
        except (UnicodeDecodeError, ValueError):
            continue
    raise ValueError("无法解析 JSON（编码未知）: %s" % path)


def load_runs(model_type):
    """收集某类模型（DCB/ENF）所有工况的提取摘要。"""
    runs = []
    pattern = os.path.join(_MODEL_ROOT, "*", "run", "*_extract_summary.json")
    for path in sorted(glob.glob(pattern)):
        s = _load_json(path)
        if s.get("type") != model_type:
            continue
        run_dir = os.path.dirname(path)
        s["_prefix"] = path[:-len("_extract_summary.json")]
        meta_path = os.path.join(os.path.dirname(run_dir), "meta.json")
        if os.path.isfile(meta_path):
            s["meta"] = _load_json(meta_path)
        runs.append(s)
    return runs


def _p_apply(run):
    """施加载荷：meta["force"]（力控制）优先，其次 TEST_CASES 登记。"""
    meta = run.get("meta") or {}
    if meta.get("control") == "force" and meta.get("force") is not None:
        return abs(meta["force"])
    tc = _find_test_case(run)
    if tc and tc.get("force") is not None:
        return abs(tc["force"])
    return None


def _find_test_case(run):
    for lst in _CASES.values():
        for tc in lst:
            if tc.get("name") == run.get("job"):
                return tc
    return None


def report_model_type(model_type):
    runs = load_runs(model_type)
    details = []
    for run in runs:
        gc = run.get("Gc")
        if gc is None:
            continue
        p_apply = _p_apply(run)
        p_dev = run.get("P_dev")
        if p_dev is None and p_apply and run.get("peak_abs_P"):
            p_dev = abs(run["peak_abs_P"] - p_apply) / p_apply
        details.append({
            "job": run.get("job"), "a0": run.get("a0"),
            "type": model_type,
            "P_apply": p_apply,
            "P_react": run.get("peak_abs_P"), "P_dev": p_dev,
            "delta_final": run.get("delta_final"),
            "Gc": gc, "Gc_source": run.get("Gc_source"),
            "Gc_x": run.get("Gc_x"),
            "front_x_expected": run.get("front_x_expected"),
            "front_check": run.get("front_check"),
            "Gc_ENRRT": run.get("Gc_ENRRT_max"),
            "Gc_VCCT": run.get("Gc_VCCT_max"),
            "GII_over_GI": run.get("GII_over_GI"),
            "monotonic": run.get("monotonic"),
            "reached": run.get("reached_full_load"),
            "frame_note": run.get("frame_note"),
            "Gc_at_delta_max": run.get("Gc_at_delta_max"),
        })
    return {"type": model_type, "n_runs": len(runs), "details": details}


_CSV_COLS = ["job", "type", "a0_mm", "P_apply_Nmm", "P_react_max_Nmm", "P_dev",
             "delta_final_mm", "Gc_Nmm", "Gc_source", "Gc_x_mm",
             "front_x_expected_mm", "front_check", "Gc_ENRRT_Nmm", "Gc_VCCT_Nmm",
             "GII_over_GI", "monotonic", "reached_full_load", "frame_note"]


def _row(d):
    def g(k, fmt="%.6g"):
        v = d.get(k)
        return "" if v is None else fmt % v if isinstance(v, float) else str(v)
    return [
        d.get("job", ""), d.get("type", ""), g("a0"),
        g("P_apply"), g("P_react"), g("P_dev"), g("delta_final"),
        g("Gc"), d.get("Gc_source", ""), g("Gc_x"), g("front_x_expected"),
        d.get("front_check", ""), g("Gc_ENRRT"), g("Gc_VCCT"),
        g("GII_over_GI"), str(d.get("monotonic")), str(d.get("reached")),
        '"%s"' % (d.get("frame_note") or ""),
    ]


def write_gc_summary(all_details):
    """两工况（全部 job）合并为最终输出表，放在 VCCT 根目录（各模型目录的上级）。

    写入防占用：PermissionError（Excel 打开中）重试 2 次，仍失败打印 warn 不抛异常。
    """
    path = os.path.join(_MODEL_ROOT, "Gc_summary.csv")

    def _do():
        with open(path, "w", encoding="utf-8-sig") as f:
            f.write(",".join(_CSV_COLS) + "\n")
            for mt in ("DCB", "ENF"):
                for d in all_details.get(mt, []):
                    f.write(",".join(_row(d)) + "\n")

    for attempt in range(3):
        try:
            _do()
            break
        except PermissionError as e:
            if attempt < 2:
                time.sleep(1.0)
                continue
            print("[report] [warn] Gc_summary.csv 文件被占用，暂不更新"
                  "（结果不受影响，重跑 report 自动补齐）：%s" % e)
            return path
    print("[report] 合并表 -> %s" % path)
    return path


def main(model_root=None, cases=None):
    global _MODEL_ROOT, _CASES
    if model_root:
        _MODEL_ROOT = model_root
    if not _MODEL_ROOT:
        raise RuntimeError("model_root 未指定：请由 run_vcct.py 调用本模块并传入"
                           " vcct_builder.MODEL_ROOT（路径统一在 run_vcct.py 维护）")
    if cases is not None:
        _CASES = cases
    out_dir = os.path.join(_MODEL_ROOT, "report")
    if not os.path.isdir(out_dir):
        os.makedirs(out_dir)
    rep = {}
    all_details = {}
    md = ["# VCCT 阶段 1 汇总（Gc 单点峰值法）", "",
          "> 方法：力控制加载至实测峰值均值 → 峰值帧裂尖 G 场沿绑定前沿 max（记录位置，",
          "> 校核 x=70−3dx ±1dx）；ENRRT 优先、内置场全零时手工闭合积分兜底；",
          "> 加载单调性检查；ENF 的 GI/GII 比值仅记录。合并表见上级目录 `Gc_summary.csv`。", ""]
    for mt in ("DCB", "ENF"):
        r = report_model_type(mt)
        rep[mt] = r
        all_details[mt] = r["details"]
        dom = "GcI" if mt == "DCB" else "GcII"
        md.append("## %s（%s）" % (mt, dom))
        md.append("")
        md.append("| job | a0 (mm) | P施加 (N/mm) | \\|P\\|反力 | 偏差 | δ_final (mm) |"
                  " %s (N/mm) | 位置x (mm) | 前沿校核 | 手工兜底 | 单调性 |" % dom)
        md.append("|---|---|---|---|---|---|---|---|---|---|---|")
        for d in r["details"]:
            # 表格行必须连续：行间空行会让 Markdown 表格渲染中断，备注一律放表后
            md.append("| %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s |" % (
                d["job"],
                _f(d["a0"]), _f(d["P_apply"]), _f(d["P_react"]),
                _pct(d["P_dev"]), _f(d["delta_final"]),
                _f(d["Gc"]), _f(d["Gc_x"]), d.get("front_check") or "",
                _f(d["Gc_VCCT"]),
                "是" if d.get("monotonic") else "否(见备注)"))
        notes = ["- 备注（%s）：%s；最大|δ|帧 %s = %s"
                 % (d["job"], d.get("frame_note") or "", dom,
                    _f(d.get("Gc_at_delta_max")))
                 for d in r["details"]
                 if not d.get("monotonic") or not d.get("reached")
                 or d.get("Gc_at_delta_max")]
        md.append("")
        md.extend(notes)
        md.append("")
        if mt == "ENF" and r["details"]:
            md.append("- GI/GII 比值（仅记录）：" + "; ".join(
                "%s=%.3f" % (d["job"], d["GII_over_GI"])
                for d in r["details"] if d.get("GII_over_GI")))
            md.append("")
        md.append("- 回填建议：`%s` → [0_MAT 材料卡](../../9_Old/0_MAT/材料卡_D-Cu-Dry.md)"
                  " 卡3（CZM `*Damage Evolution`）与 卡4（VCCT Gn/Gs）。"
                  % dom)
        md.append("")

    with open(os.path.join(out_dir, "report.json"), "w", encoding="utf-8") as f:
        json.dump(rep, f, indent=2, ensure_ascii=False)
    with open(os.path.join(out_dir, "report.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(md) + "\n")
    write_gc_summary(all_details)
    print("[report] written to %s" % out_dir)


def _f(v):
    return "N/A" if v is None else ("%.4g" % v if isinstance(v, float) else str(v))


def _pct(v):
    return "N/A" if v is None else "%.2f%%" % (v * 100.0)


if __name__ == "__main__":
    raise SystemExit("请由 run_vcct.py 调用 report（路径统一在 run_vcct.py 维护）")
