# -*- coding: utf-8 -*-
"""CZM_V3 结果提取（在 Abaqus Python 环境下运行）：

    abaqus python czm_v3_extract_odb.py <job.odb> <meta.json> <out_prefix>

提取内容（建模流程说明 §3.1 ③④ / CZM参数拟合流程 §4~§6）：
  1. 加载/支点 U2/RF2 历史 + ALLVD/ALLIE 能量历史 → <prefix>_history.csv
  2. P–δ 曲线（位移控制）→ <prefix>_p_delta.csv（留档）
     · DCB：δ = RP_UP U2 − RP_LOW U2，P = |RP_UP RF2|；
     · ENF：δ = 梁顶加载节点（LOAD_NODES）U2；
       P = |SUP_L RF2| + |SUP_R RF2|——辊轴模式（meta.roller=True）为
       RP_SUP_L/RP_SUP_R 反力（支承经接触传递，节点 RF2 不含支反力），
       无辊轴模式为 SUPPORT_L/R_NODES 反力；集合名经 meta["history_setnames"]。
  3. CSDMG 沿帧序列（max、位置 x、损伤节点数）→ <prefix>_csdmg.csv
  4. 汇总 JSON：P_peak/δ_peak/δ_final、ALLVD、ALLVD/(Gc·粘接面积)（<5% 只读自检）、
     CSDMG 平滑性（单帧损伤节点最大跳变比例）→ <prefix>_summary.json

兼容 Python 2.7 / 3.x（Abaqus 2020~2024）；py2 编码处理与 ODB 历史读取的
辅助函数自带于本文件（自包含，不依赖其他子目录脚本）。
"""

import json
import os
import sys

from odbAccess import openOdb

# Abaqus（2020/2023 均为 Python 2.7）：stdout 为 ascii，需显式编码
# （py3 用 reconfigure）。注意 py2 的 codecs.StreamWriter 只接受 unicode：
# print 一个含中文的 str 字节串（源文件 utf-8）会按 ascii 解码直接崩
# （UnicodeDecodeError: 'ascii' codec can't decode byte 0xe7），故包装层
# 先把 str 按 utf-8 解码成 unicode 再写入。
try:
    if sys.version_info[0] >= 3 and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    elif sys.version_info[0] < 3:
        import codecs

        class _Utf8Stdout(object):
            """py2 stdout 包装：str(utf-8 字节) -> unicode -> utf-8 编码输出。"""

            def __init__(self, stream):
                # getwriter 只收编码名；errors 传给返回的工厂函数
                self._w = codecs.getwriter("utf-8")(stream, "replace")

            def write(self, data):
                if isinstance(data, str):        # py2: str=字节串
                    data = data.decode("utf-8", "replace")
                self._w.write(data)

            def flush(self):
                try:
                    self._w.flush()
                except Exception:
                    pass

        sys.stdout = _Utf8Stdout(sys.stdout)
except Exception:
    pass


# py2/3 统一 Unicode 处理：
# py2 的 json.dumps(ensure_ascii=False) 在拼接 str/unicode 混合块时按 ascii
# 解码 str 块，任何含非 ASCII（如 "±"、"中文"）的 str 值都会崩
# （UnicodeDecodeError: 'ascii' codec ...）。写入/序列化前统一转 unicode。
try:
    _TEXT = unicode
    _BYTES = str
except NameError:
    _TEXT = str
    _BYTES = bytes


def to_unicode(value):
    """任意文本安全转 unicode（str 字节串按 utf-8 解码，失败逐级降级）。"""
    if value is None:
        return None
    if isinstance(value, _TEXT):
        return value
    if isinstance(value, _BYTES):
        for enc in ("utf-8", "gb18030", "latin-1"):
            try:
                return value.decode(enc)
            except Exception:
                pass
    return _TEXT(value)


def to_unicode_obj(obj):
    """递归把 dict/list/tuple 里的所有 str 键值转成 unicode；
    py3 下同时把 numpy 标量/数组转成 Python 原生数值（Abaqus 2026 ODB
    返回 float32/int32，json.dumps 无法序列化，旧版返回 float 故未暴露）。"""
    if sys.version_info[0] >= 3:
        if isinstance(obj, dict):
            return dict((k, to_unicode_obj(v)) for k, v in obj.items())
        if isinstance(obj, (list, tuple)):
            return [to_unicode_obj(x) for x in obj]
        if type(obj).__module__ == "numpy":
            return obj.tolist()
    if isinstance(obj, dict):
        return dict((to_unicode(k), to_unicode_obj(v)) for k, v in obj.items())
    if isinstance(obj, (list, tuple)):
        return [to_unicode_obj(x) for x in obj]
    return to_unicode(obj) if isinstance(obj, (_TEXT, _BYTES)) else obj


def find_rp_label(asm, name, fallback):
    """RP 节点号：装配级 nodeSet -> instance 级 nodeSet -> meta 记录的编号。"""
    try:
        nodes = asm.nodeSets[name].nodes
        node = nodes[0][0] if isinstance(nodes[0], (list, tuple)) else nodes[0]
        return node.label
    except Exception:
        pass
    for iname in asm.instances.keys():
        inst = asm.instances[iname]
        try:
            if name in inst.nodeSets.keys():
                nodes = inst.nodeSets[name].nodes
                node = nodes[0][0] if isinstance(nodes[0], (list, tuple)) else nodes[0]
                return node.label
        except Exception:
            continue
    return fallback


def extract_rp_histories(odb, rp_keys):
    """rp_keys: {name: [匹配串, ...]}，返回 {name: [(全局时间, U2, RF2)]}。

    匹配串用完整形式（ASSEMBLY.<instance>.<label>），避免不同实例同编号节点误匹配；
    匹配大小写不敏感（ODB region 名为 "Node PART-1-1.<label>"，实例名大写）。
    多步分析用 step.totalTime 作起点偏移
    （Abaqus ODB 中 totalTime = 该步起始时刻的累计时间，非步长）。
    """
    acc = {}    # name -> {time: [U2, RF2]}
    for _, step in odb.steps.items():
        t_off = step.totalTime
        for rname, region in step.historyRegions.items():
            hit = None
            ru = rname.upper()
            for name, keys in rp_keys.items():
                for key in keys:
                    if key and key.upper() in ru:
                        hit = name
                        break
                if hit:
                    break
            if hit is None or "U2" not in region.historyOutputs.keys():
                continue
            slots = acc.setdefault(hit, {})
            for t, v in region.historyOutputs["U2"].data:
                slots.setdefault(t_off + t, [t_off + t, v, 0.0])
            if "RF2" in region.historyOutputs:
                for t, v in region.historyOutputs["RF2"].data:
                    if t_off + t in slots:
                        slots[t_off + t][2] = v
                    else:
                        slots[t_off + t] = [t_off + t, 0.0, v]
    out = {}
    for name, slots in acc.items():
        out[name] = [slots[t] for t in sorted(slots.keys())]
    return out


def _instance(odb, prefix_name):
    for key in odb.rootAssembly.instances.keys():
        if key.upper().startswith(prefix_name.upper()):
            return odb.rootAssembly.instances[key], key
    raise RuntimeError("instance not found: %s" % prefix_name)


def _energy_final(odb, names=("ALLVD", "ALLIE", "ALLDMD", "ALLSD")):
    """全模型能量历史最终值 {name: (t, value)}（能量为全过程累计量，取最末值）。"""
    out = {}
    for _, step in odb.steps.items():
        t_off = step.totalTime
        for _rname, region in step.historyRegions.items():
            for nm in names:
                if nm in region.historyOutputs.keys():
                    for t, v in region.historyOutputs[nm].data:
                        if nm not in out or (t_off + t) >= out[nm][0]:
                            out[nm] = (t_off + t, v)
    return out


def _csdmg_series(odb, inst, lbl2x):
    """各帧 CSDMG（内聚损伤标量）：(t, max, max位置x, 损伤节点数, 中段损伤节点数)。

    中段 = 0.5 <= CSDMG <= 0.95（FPZ 内部，区别于已完全损伤的 1.0）。
    ODB 中接触场键名带接触对后缀（如 'CSDMG    ASSEMBLY_PART-1-1_BOND_FACE/...'），
    须按键名首词匹配，不能用精确名 'CSDMG'。
    """
    out = []
    for _, step in odb.steps.items():
        t_off = step.totalTime
        for frame in step.frames:
            fo = frame.fieldOutputs
            keys = [k for k in fo.keys() if k.split()[0].upper() == "CSDMG"]
            if not keys:
                continue
            mx, mx_lbl, cnt, cnt_mid, got = 0.0, None, 0, 0, False
            for k in keys:
                try:
                    vals = fo[k].values
                except Exception:
                    continue
                for v in vals:
                    got = True
                    dat = v.data
                    val = dat if isinstance(dat, (int, float)) else dat[0]
                    if val > mx:
                        mx, mx_lbl = val, v.nodeLabel
                    if val > 1e-8:
                        cnt += 1
                    if 0.5 <= val <= 0.95:
                        cnt_mid += 1
            if not got:
                continue
            out.append((t_off + frame.frameValue, mx,
                        lbl2x.get(mx_lbl), cnt, cnt_mid))
    return out


def main():
    if len(sys.argv) < 4:
        print("usage: abaqus python czm_v3_extract_odb.py <job.odb> <meta.json> <out_prefix>")
        return 2
    odb_path, meta_path, prefix = sys.argv[1], sys.argv[2], sys.argv[3]
    with open(meta_path, "r", encoding="utf-8", errors="replace") as f:
        meta = json.load(f)
    mtype = meta.get("type")
    czm = meta.get("czm", {})
    x_bond = float(meta.get("x_bond", 70.0))

    odb = openOdb(odb_path, readOnly=True)
    asm = odb.rootAssembly

    # ---- 加载/支点历史 ----
    # DCB：装配级 RP（RP_UP/RP_LOW）；
    # ENF：三点加载集合（meta["history_sets"] + meta["history_setnames"]）——
    #      辊轴模式 SUP_L/SUP_R = RP_SUP_L/RP_SUP_R（P 取支撑辊轴 RP 反力之和），
    #      无辊轴模式 = SUPPORT_L/R_NODES（P 取支点节点反力之和）；δ 恒取梁顶
    #      加载节点 LOAD_NODES 的 U2（口径与 VCCT 一致，辊轴有无可对比）。
    hist_order = ["RP_UP", "RP_LOW"] if mtype == "DCB" else ["LOAD", "SUP_L", "SUP_R"]
    rp_keys = {}
    if mtype == "DCB":
        for idx, nm in enumerate(hist_order):
            lbl = find_rp_label(asm, nm, 900001 + idx)
            rp_keys[nm] = ["ASSEMBLY.%d" % lbl]
            print("[extract] %s -> node %d" % (nm, lbl))
    else:
        hist_sets = meta.get("history_sets") or {}
        setnames = meta.get("history_setnames") or {
            "LOAD": "LOAD_NODES", "SUP_L": "SUPPORT_L_NODES",
            "SUP_R": "SUPPORT_R_NODES"}
        for nm in hist_order:
            inst, lbl = hist_sets[nm]
            setname = setnames.get(nm) or {
                "LOAD": "LOAD_NODES", "SUP_L": "SUPPORT_L_NODES",
                "SUP_R": "SUPPORT_R_NODES"}[nm]
            rp_keys[nm] = ["ASSEMBLY.%s" % setname, "Node ASSEMBLY.%s" % setname,
                           "ASSEMBLY.%s.%d" % (inst, lbl), "%s.%d" % (inst, lbl),
                           "ASSEMBLY.%d" % lbl]
            print("[extract] %s -> %s (node %d, instance %s)" % (nm, setname, lbl, inst))

    hist = extract_rp_histories(odb, rp_keys)

    # ---- P–δ 序列（2026-11-25 口径：力/位移提取点 = 加载点；位移控制）----
    #   DCB：δ=U2(RP_UP)（加载点 RP_UP；RP_LOW 全固定端反力仅诊断）；
    #        P=|RF2(RP_UP)|（加载点反力）。
    #   ENF：δ=U2(LOAD)（梁顶加载节点）；P=|RF2(LOAD)|（加载点反力）。
    #        支点反力之和 = |RF2_SUP_L|+|RF2_SUP_R| 仅作诊断（稳定化阻尼会
    #        在"支点反力和"与"加载点反力"之间留下缺口，见 summary.P_support_peak）。
    if mtype == "DCB":
        up = dict((r[0], r) for r in hist.get("RP_UP", []))
        low = dict((r[0], r) for r in hist.get("RP_LOW", []))
        common = sorted(set(up.keys()) & set(low.keys()))
        deltas = [(t, up[t][1]) for t in common]            # 加载点 RP_UP 下压位移
        ps = [(t, abs(up[t][2])) for t in common]           # 加载点反力 = P
        ps_diag = [(t, abs(low[t][2])) for t in common]     # 诊断：RP_LOW 固定端反力
    else:
        ld = dict((r[0], r) for r in hist.get("LOAD", []))
        sl = dict((r[0], r) for r in hist.get("SUP_L", []))
        sr = dict((r[0], r) for r in hist.get("SUP_R", []))
        common = sorted(set(ld.keys()) & set(sl.keys()) & set(sr.keys()))
        deltas = [(t, ld[t][1]) for t in common]            # 梁顶加载节点下压位移
        ps = [(t, abs(ld[t][2])) for t in common]           # 加载点反力 = P
        ps_diag = [(t, abs(sl[t][2]) + abs(sr[t][2]))      # 诊断：两支点反力之和
                   for t in common]
    p_support_peak = max([p for _t, p in ps_diag]) if ps_diag else None

    # 峰值取"初始单调段最大力"（两种模型统一）：
    # 从加载起点起，|P| 首次显著回落（>1%）之前的最大值 = 初始上升段峰值；
    # 1% 以内的微小波动视为噪声。峰后若结构二次承载升得更高（如 ENF 臂弯曲峰），
    # 记入 P_max_global 仅作参考，不作为与试验比对的目标值。
    p_dict = dict(ps)
    d_dict = dict(deltas)
    if ps:
        f = [p for _t, p in ps]
        k = 0
        for i in range(1, len(f)):
            if f[i] >= f[k]:
                k = i
            elif f[i] < 0.99 * f[k]:
                break
        t_peak, p_peak = ps[k]
        delta_peak = d_dict.get(t_peak)
        t_max_all, p_max_all = max(ps, key=lambda r: r[1])
    else:
        t_peak = p_peak = delta_peak = None
        t_max_all = p_max_all = None
    delta_final = deltas[-1][1] if deltas else None
    p_final = p_dict.get(deltas[-1][0]) if deltas else None

    # 加载位移单调性（位移控制应恒单调，非单调说明自动减增量回退，仅记录）
    delta_monotonic = True
    prev = None
    for _t, d in deltas:
        if prev is not None and abs(d) < abs(prev) * (1.0 - 1e-9):
            delta_monotonic = False
        prev = d

    # ---- 能量（ALLSD=静力稳定化耗散；ALLVD=黏性耗散，无 *Damping 恒 0）----
    #   只读自检：ALLSD/(Gc·L_bond) < 5%（旧口径误用 ALLVD，见防误杀改造记录）
    energies = _energy_final(odb)
    allvd = energies.get("ALLVD", (None, None))[1]
    allie = energies.get("ALLIE", (None, None))[1]
    alldmd = energies.get("ALLDMD", (None, None))[1]
    allsd = energies.get("ALLSD", (None, None))[1]
    gc = czm.get("Gc")
    gc_area = gc * x_bond if (gc and x_bond) else None        # N/mm × mm = N·mm（单位宽度）
    allvd_ratio = (allvd / gc_area) if (allvd is not None and gc_area) else None
    allsd_ratio = (allsd / gc_area) if (allsd is not None and gc_area) else None

    # ---- CSDMG 沿帧序列（平滑扩展只读自检）----
    inst1, _ = _instance(odb, "Part-1")
    lbl2x = dict((n.label, round(n.coordinates[0], 4)) for n in inst1.nodes)
    csd = _csdmg_series(odb, inst1, lbl2x)
    csd_max, csd_x, cnt_final, cnt_mid_final = 0.0, None, 0, 0
    for _t, mx, x4, cnt, cnt_mid in csd:
        if mx >= csd_max:
            csd_max, csd_x = mx, x4
        cnt_final = max(cnt_final, cnt)
        cnt_mid_final = max(cnt_mid_final, cnt_mid)
    # 峰值时刻的损伤状态（取时间最接近 t_peak 的帧）
    csd_at_peak = None
    if t_peak is not None and csd:
        csd_at_peak = min(csd, key=lambda r: abs(r[0] - t_peak))[1]
    # 平滑性：相邻帧损伤节点数最大跳变 / 最终损伤节点数（仅记录，不判据）
    jump = 0.0
    for i in range(1, len(csd)):
        d = csd[i][3] - csd[i - 1][3]
        if cnt_final:
            jump = max(jump, abs(d) / float(cnt_final))
    n_frames = len(csd)

    # ---- history 宽表（加载点 + 能量）----
    with open(prefix + "_history.csv", "w") as f:
        cols = ["time"]
        for nm in hist_order:
            cols += ["U2_" + nm, "RF2_" + nm]
        cols += ["ALLVD", "ALLIE", "ALLDMD", "ALLSD"]
        f.write(",".join(cols) + "\n")
        times = set(r[0] for r in deltas)
        for nm in hist_order:
            for row in hist.get(nm, []):
                times.add(row[0])
        e_rows = {}
        for _, step in odb.steps.items():
            t_off = step.totalTime
            for _rn, region in step.historyRegions.items():
                for nm in ("ALLVD", "ALLIE", "ALLDMD", "ALLSD"):
                    if nm in region.historyOutputs.keys():
                        for t, v in region.historyOutputs[nm].data:
                            e_rows.setdefault(t_off + t, {})[nm] = v
        for t in sorted(times):
            vals = [t]
            for nm in hist_order:
                got = dict((row[0], row) for row in hist.get(nm, []))
                row = got.get(t)
                vals += [row[1] if row else "", row[2] if row else ""]
            e = e_rows.get(t, {})
            vals += [e.get("ALLVD", ""), e.get("ALLIE", ""), e.get("ALLDMD", ""),
                     e.get("ALLSD", "")]
            f.write(",".join("%.8g" % v if v != "" else "" for v in vals) + "\n")

    # ---- P–δ 曲线留档 ----
    with open(prefix + "_p_delta.csv", "w") as f:
        f.write("time,delta_mm,P_Nmm\n")
        for t, d in deltas:
            f.write("%.8g,%.8g,%.8g\n" % (t, d, p_dict.get(t, 0.0)))

    # ---- CSDMG 序列 ----
    with open(prefix + "_csdmg.csv", "w") as f:
        f.write("time,CSDMG_max,CSDMG_x_mm,n_damaged_nodes,n_damaged_mid\n")
        for t, mx, x4, cnt, cnt_mid in csd:
            f.write("%.8g,%s,%s,%d,%d\n" % (t,
                    "" if mx is None else "%.6g" % mx,
                    "" if x4 is None else "%.4g" % x4, cnt, cnt_mid))

    summary = {
        "odb": os.path.basename(odb_path),
        "job": meta.get("name"),
        "type": mtype,
        "control": "disp",
        "roller": bool(meta.get("roller")),
        "disp_target": meta.get("disp"),
        "n_history_points": len(deltas),
        "delta_loading_monotonic": delta_monotonic,
        "P_peak": p_peak,                    # 初始单调段最大力 N/mm（比对值，加载点口径）
        "delta_peak": delta_peak,            # 初始单调段峰值对应位移 mm（加载点）
        "P_max_global": p_max_all,           # 全曲线最大力（仅参考，不作比对）
        "P_support_peak": p_support_peak,    # 诊断：支点/固定端反力峰值（与加载点
                                             #   口径之差 = 稳定化阻尼耗能占比）
        "t_max_global": t_max_all,
        "P_final": p_final, "delta_final": delta_final,
        "t_peak": t_peak,
        "ALLVD": allvd, "ALLIE": allie, "ALLDMD": alldmd, "ALLSD": allsd,
        "Gc": gc, "bond_len_mm": x_bond,
        "ALLVD_over_GcA": allvd_ratio,       # 黏性耗散（无阻尼恒 0，保留历史兼容）
        "ALLSD_over_GcA": allsd_ratio,       # 静力稳定化耗散 / (Gc·粘接面积)，<5% 只读自检
        "CSDMG_max": csd_max, "CSDMG_x": csd_x,
        "CSDMG_at_peak": csd_at_peak,
        "n_damaged_nodes": cnt_final, "n_damaged_mid": cnt_mid_final,
        "n_frames_damaged": sum(1 for _t, _m, _x, c, _cm in csd if c > 0),
        "CSDMG_max_jump_ratio": jump,        # 单帧损伤节点最大跳变比例（平滑性，仅记录）
        "n_frames": n_frames,
        "Tn": czm.get("Tn"), "Ts": czm.get("Ts"),
        "Kn": czm.get("Kn"), "Ks": czm.get("Ks"),
    }
    txt = json.dumps(to_unicode_obj(summary), indent=2, ensure_ascii=False)
    if sys.version_info[0] >= 3:
        with open(prefix + "_summary.json", "w", encoding="utf-8") as f:
            f.write(txt)
    else:
        with open(prefix + "_summary.json", "w") as f:
            f.write(txt.encode("utf-8"))

    print("[extract] done: %s_summary.json" % prefix)
    print("[extract] %s" % txt)
    odb.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
