# -*- coding: utf-8 -*-
"""VCCT 结果提取（在 Abaqus Python 环境下运行）：

    abaqus python vcct_extract_odb.py <job.odb> <meta.json> <out_prefix>

提取内容（建模流程说明 §3.1 / CZM参数拟合流程 §3，Gc 单点峰值法）：
  1. 加载/支点 U2 / RF2 历史（DCB=RP_UP/RP_LOW；ENF 三点加载=LOAD/SUP_L/SUP_R 节点）
     -> <prefix>_history.csv（宽表：time, U2_<name>, RF2_<name> ...）
     ★ P–δ 口径（2026-11-25）：力/位移提取点 = 加载点——力控 P=施加 ramp
       |force|·t、位移控 P=加载点反力；δ 恒取加载点（DCB=RP_UP，ENF=LOAD）。
       支点/固定端反力仅作诊断（summary.P_support_* / P_dev）。
  2. 各增量步能量释放率：ENRRT 场（扩展后非零）+ 手工闭合积分（兜底），
     各给"裂尖窗口值"与"沿绑定前沿 max（含位置 x）"两套
     -> <prefix>_g.csv
  3. 最终帧沿绑定前沿的 G 分布（Gc 单点峰值法的 max 即出自此处，DCB 主导 GI /
     ENF 主导 GII）-> <prefix>_g_profile.csv
  4. 汇总 JSON：P–δ、Gc（峰值帧沿前沿 max + 位置校核 ±1dx）、单调性、取帧说明、
     ENF 的 GI/GII 比值（仅记录）-> <prefix>_summary.json

兼容 Python 2.7 / 3.x（Abaqus 2020~2024）。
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


# py2/3 统一 Unicode 处理（参照 Extract_odb_set_v11.py 的做法）：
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
    多步分析（ENF Step-1/Step-2）用 step.totalTime 作起点偏移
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


def _iface_cols(inst, side):
    """{round(x,4): (label, y)}：每个 x 列取一个界面节点（side='low' 取该列
    最低节点=上臂底面，side='up' 取最高节点=下臂顶面），用于组装绑定前沿
    及其"后方一列"。round(…,4) 可吸收 ODB float32 坐标误差（~3e-6）。"""
    best = {}
    for n in inst.nodes:
        x = round(n.coordinates[0], 4)
        y = n.coordinates[1]
        cur = best.get(x)
        if cur is None or (side == "low" and y < cur[1]) \
                or (side == "up" and y > cur[1]):
            best[x] = (n.label, y)
    return best


def _iface_region(inst, kind):
    """取建模时创建的提取集合（kind='node'→IF_NODES，'elem'→IFACE_ELS）。

    旧 ODB 无这些集合时返回 None（回退整 instance 扫描，结果口径不变）。
    """
    try:
        if kind == "node":
            return inst.nodeSets["IF_NODES"]
        return inst.elementSets["IFACE_ELS"]
    except Exception:                    # py2 ODB API 抛 AbaqusException
        return None


def _field_dict(frame, fo_name, inst, region=None):
    """帧内某 node 场（U/RF）在该 instance 上 {label: (v1, v2)}。

    region 传建模集合（IF_NODES）时只读集合内节点——闭合积分只用到界面行
    （前沿节点 + 后方一列），避免每帧搬全模型 27 万节点（提取提速 ~100 倍）；
    region=None 退化为整个 instance（旧 ODB 兼容）。
    """
    f = frame.fieldOutputs[fo_name]
    sub = f.getSubset(region=region if region is not None else inst)
    d = {}
    for v in sub.values:
        dat = v.data
        if isinstance(dat, float) or isinstance(dat, int):
            d[v.nodeLabel] = (dat, dat)
        else:
            d[v.nodeLabel] = (dat[0], dat[1])
    return d


def _nforc_keys(frame):
    """ODB 中 NFORC 的键名：可能为单一场 "NFORC"（2 分量），也可能按分量
    拆成 NFORC1/NFORC2（*Element Output, directions=YES 时的实际写法）。"""
    return [k for k in frame.fieldOutputs.keys()
            if k.strip() and k.strip().upper().split()[0].startswith("NFORC")]


def _nforc_dict(frame, inst, region=None):
    """帧内 NFORC（element-nodal 力）按节点聚合：{label: (f1, f2)}。

    同一节点被多个单元贡献 → 相加 = 该节点总内力（= tie 传递的约束力，
    bonded 节点的 RF 输出为 0，故 VCCT 提取用 NFORC）。
    region 传建模单元集（IFACE_ELS，界面一行单元）时只读该行——界面行节点
    只被界面行单元共享，聚合值与全模型读取完全一致（非近似）；
    region=None 退化为整个 instance（旧 ODB 兼容）。
    """
    d = {}
    for key in _nforc_keys(frame):
        head = key.strip().upper().split()[0]
        sub = frame.fieldOutputs[key].getSubset(region=region if region is not None else inst)
        for v in sub.values:
            dat = v.data
            cur = d.setdefault(v.nodeLabel, [0.0, 0.0])
            if isinstance(dat, (int, float)):
                if head.endswith("1"):
                    cur[0] += dat
                elif head.endswith("2"):
                    cur[1] += dat
                else:
                    cur[0] += dat
                    cur[1] += dat
            else:
                cur[0] += dat[0]
                cur[1] += dat[1]
    return dict((k, (v[0], v[1])) for k, v in d.items())


def _enrrt_dicts(frame):
    """帧内 ENRRT/EFENRRTR 场聚合为 {label: [GI, GII]}。

    ODB 中按模式分量命名：ENRRT11=GI、ENRRT12=GII（键名后可跟接触对名）；
    EFENRRTR（能量释放率比）作为 GI 兜底。无场返回 None。
    """
    fo = frame.fieldOutputs
    hit = False
    enr = {}
    for key in fo.keys():
        head = key.strip().split()[0] if key.strip() else ""
        if not (head.startswith("ENRRT") or head.startswith("EFENRRTR")):
            continue
        hit = True
        if head.endswith("12"):
            idx = 1
        elif head.endswith("11") or head.startswith("EFENRRTR"):
            idx = 0
        else:
            idx = None
        for v in fo[key].values:
            dat = v.data
            cur = enr.setdefault(v.nodeLabel, [0.0, 0.0])
            if isinstance(dat, (int, float)):
                cur[idx if idx is not None else 0] += dat
            elif idx is None:
                cur[0] += dat[0]
                cur[1] += dat[1]
            else:
                cur[idx] += dat[0]
    return enr if hit else None


def _pair_front_behind(cols1, cols2, front, bond_right=False):
    """前沿节点 → "后方一列" 配对（A05，纯函数便于独立验证）。

    输入：cols1/cols2 = _iface_cols 输出（{round(x,4): (label, y)}），
    front = [(x, label), ...]。bond_right=False（粘接段在左）后方列取 x
    右侧最近一列（裂缝侧）；True（粘接段在右，标准 ENF）取 x 左侧最近一列。
    返回 {label: (up_lbl, low_lbl, gap, elen)}：非均匀网格下 x±dx 处可能无列
    （旧实现按 round(x+dx,4) 精确取列会整列静默丢失），
    elen = 实际相邻列距（均匀网格时 = dx，闭合公式口径不变）。
    """
    xs1 = sorted(cols1.keys())

    def _next_col(x):
        if bond_right:
            for xv in reversed(xs1):
                if xv < x - 1e-9:
                    return xv
            return None
        for xv in xs1:
            if xv > x + 1e-9:
                return xv
        return None

    behind = {}
    for x4, lbl in front:
        x_next = _next_col(x4)
        if x_next is None:
            continue
        up = cols1.get(x_next)
        lo = cols2.get(x_next)
        if up and lo:
            behind[lbl] = (up[0], lo[0], up[1] - lo[1], abs(x_next - x4))
    return behind


def extract_frames(odb, meta):
    """单次遍历所有帧，合并 ENRRT 场与手工 VCCT 闭合积分。

    前沿节点 = 上臂（Part-1）界面节点（y≈0）：
      bond_side=left（粘接段在左，现行约定）：0 <= x <= tip_x；
      bond_side=right（粘接段在右，标准 ENF）：tip_x <= x；
      tip_x 取自 meta（NTIED 端部放松后的实际裂尖）；
    每个前沿节点的"后方一列"取裂缝侧最近列（left→x+dx，right→x−dx）处
    上臂最低/下臂最高节点，
    初始间隙 gap = 该两节点初始 y 坐标差（粘接段为 0，勿用 meta.crack_gap_mm）。

    返回 (rows, profile, n_front)：
      rows: [{"t", "gi_enr", "gii_enr",           # ENRRT 裂尖窗口(±2dx)最大值
              "gi_vcct", "gii_vcct",              # 手工闭合 裂尖窗口值
              "gi_enr_max", "gi_enr_x",           # ENRRT 沿前沿 max（值, 位置x）
              "gii_enr_max", "gii_enr_x",
              "gi_vcct_max", "gi_vcct_x",         # 手工闭合 沿前沿 max
              "gii_vcct_max", "gii_vcct_x"}]
      profile: (t, [(x, gi_enr, gii_enr, gi_vcct, gii_vcct), ...]) 最后一帧分布
    """
    tip_x = float(meta["tip_x"])
    dx = float(meta["dx"])
    tol = 1e-4
    inst1, _ = _instance(odb, "Part-1")
    inst2, _ = _instance(odb, "Part-2")
    cols1 = _iface_cols(inst1, "low")
    cols2 = _iface_cols(inst2, "up")
    lbl2x = dict((v[0], k) for k, v in cols1.items())

    # 提取集合（建模时创建）：U/RF 只读界面行节点，NFORC 只读界面行单元
    nset1 = _iface_region(inst1, "node")
    nset2 = _iface_region(inst2, "node")
    els1 = _iface_region(inst1, "elem")
    els2 = _iface_region(inst2, "elem")
    if nset1 and nset2 and els1 and els2:
        print("[extract] 集合子集读取: IF_NODES(%d/%d) IFACE_ELS(%d/%d)"
              % (len(nset1.nodes), len(nset2.nodes), len(els1.elements), len(els2.elements)))
    else:
        print("[extract] ODB 无提取集合，回退整 instance 扫描（旧 ODB 兼容）")

    bond_right = meta.get("bond_side", "left") == "right"
    front = []
    for x4 in sorted(cols1.keys()):
        lbl, y = cols1[x4]
        if abs(y) > tol:
            continue
        if bond_right:
            on_bond = x4 >= tip_x - tol
        else:
            on_bond = -tol <= x4 <= tip_x + tol
        if on_bond:
            front.append((x4, lbl))
    if not front:
        raise RuntimeError("未找到绑定前沿节点（tip_x=%g，bond_side=%s，请核对 meta）"
                           % (tip_x, "right" if bond_right else "left"))
    # A05：后方配对取裂缝侧最近列 + 实际单元长度（见 _pair_front_behind）
    behind = _pair_front_behind(cols1, cols2, front, bond_right)
    print("[extract] 绑定前沿节点 %d 个（x%s%g，bond_side=%s，名义 dx=%g，"
          "后方配对 %d 个，单元长度 %s）"
          % (len(front), ">=" if bond_right else "0~", tip_x,
             "right" if bond_right else "left", dx, len(behind),
             "均匀=%.4g" % dx if all(
                 abs(b[3] - dx) <= 1e-4 for b in behind.values())
             else "非均匀（按实际单元长度）"))

    rows = []
    profile = None
    for _, step in odb.steps.items():
        t_off = step.totalTime      # 步起始累计时间
        for frame in step.frames:
            fo = frame.fieldOutputs
            if "U" not in fo.keys():
                continue
            t = t_off + frame.frameValue
            enr = _enrrt_dicts(frame)
            u1 = _field_dict(frame, "U", inst1, nset1)
            u2 = _field_dict(frame, "U", inst2, nset2)
            nkeys = _nforc_keys(frame)
            nf1 = _nforc_dict(frame, inst1, els1) if nkeys else {}
            nf2 = _nforc_dict(frame, inst2, els2) if nkeys else {}
            rf1 = _field_dict(frame, "RF", inst1, nset1) if not nkeys else None

            row = {"t": t, "gi_enr": None, "gii_enr": None,
                   "gi_vcct": None, "gii_vcct": None,
                   "gi_enr_max": None, "gi_enr_x": None,
                   "gii_enr_max": None, "gii_enr_x": None,
                   "gi_vcct_max": None, "gi_vcct_x": None,
                   "gii_vcct_max": None, "gii_vcct_x": None}
            prof = []
            for x4, lbl in front:
                b = behind.get(lbl)
                if b is None:
                    continue
                b_up, b_low, gap, elen = b
                if elen <= 0.0:
                    continue
                uu = u1.get(b_up, (0.0, 0.0))
                ul = u2.get(b_low, (0.0, 0.0))
                dv = (uu[1] - ul[1]) - gap          # 张开（扣除初始间隙）
                du = uu[0] - ul[0]                  # 滑移
                f1 = nf1.get(lbl, (0.0, 0.0))
                f2 = nf2.get(lbl, (0.0, 0.0))
                f = f1 if abs(f1[1]) >= abs(f2[1]) else f2   # 两侧取模较大者
                if rf1 is not None:                  # 兼容旧 ODB（无 NFORC）
                    f = rf1.get(lbl, (0.0, 0.0))
                gi_v = abs(f[1] * dv) / (2.0 * elen)   # A05：实际单元长度
                gii_v = abs(f[0] * du) / (2.0 * elen)
                ev = enr.get(lbl) if enr else None
                prof.append((x4,
                             None if ev is None else ev[0],
                             None if ev is None else ev[1],
                             gi_v, gii_v))
                if row["gi_vcct_max"] is None or gi_v > row["gi_vcct_max"]:
                    row["gi_vcct_max"], row["gi_vcct_x"] = gi_v, x4
                if row["gii_vcct_max"] is None or gii_v > row["gii_vcct_max"]:
                    row["gii_vcct_max"], row["gii_vcct_x"] = gii_v, x4
                if abs(x4 - tip_x) <= 2.0 * dx:      # 裂尖窗口（兼容旧口径）
                    if row["gi_vcct"] is None or gi_v > row["gi_vcct"]:
                        row["gi_vcct"] = gi_v
                    if row["gii_vcct"] is None or gii_v > row["gii_vcct"]:
                        row["gii_vcct"] = gii_v

            if enr:
                for lbl, (a, b2) in enr.items():
                    x4 = lbl2x.get(lbl)
                    if x4 is None:
                        continue
                    if abs(x4 - tip_x) <= 2.0 * dx:
                        if row["gi_enr"] is None or a > row["gi_enr"]:
                            row["gi_enr"] = a
                        if row["gii_enr"] is None or b2 > row["gii_enr"]:
                            row["gii_enr"] = b2
                    on_bond = (x4 >= tip_x - tol if bond_right
                               else x4 <= tip_x + tol)   # 绑定段（前沿及后方）
                    if on_bond:
                        if row["gi_enr_max"] is None or a > row["gi_enr_max"]:
                            row["gi_enr_max"], row["gi_enr_x"] = a, x4
                        if row["gii_enr_max"] is None or b2 > row["gii_enr_max"]:
                            row["gii_enr_max"], row["gii_enr_x"] = b2, x4
            rows.append(row)
            profile = (t, prof)                       # 保留最后一帧分布
    return rows, profile, len(front)


def _fmt(v):
    return "" if v is None else "%.8g" % v


def main():
    if len(sys.argv) < 4:
        print("usage: abaqus python vcct_extract_odb.py <job.odb> <meta.json> <out_prefix>")
        return 2
    odb_path, meta_path, prefix = sys.argv[1], sys.argv[2], sys.argv[3]
    with open(meta_path, "r", encoding="utf-8", errors="replace") as f:
        meta = json.load(f)
    mtype = meta.get("type")
    dom = "gii" if mtype == "ENF" else "gi"           # 主导模式分量

    odb = openOdb(odb_path, readOnly=True)
    asm = odb.rootAssembly

    # 历史输出节点：DCB=装配级 RP；ENF=三点加载节点或辊轴 RP（meta["history_sets"]
    # + meta["history_setnames"]，辊轴模式 P 取自支撑辊轴 RP 反力）
    hist_sets = meta.get("history_sets") or {}
    setnames = meta.get("history_setnames") or {
        "LOAD": "LOAD_NODES", "SUP_L": "SUPPORT_L_NODES", "SUP_R": "SUPPORT_R_NODES"}
    rp_keys = {}
    if hist_sets:
        for nm, (inst, lbl) in hist_sets.items():
            setname = setnames.get(nm) or {
                "LOAD": "LOAD_NODES", "SUP_L": "SUPPORT_L_NODES",
                "SUP_R": "SUPPORT_R_NODES"}[nm]
            rp_keys[nm] = ["ASSEMBLY.%s" % setname, "Node ASSEMBLY.%s" % setname,
                           "ASSEMBLY.%s.%d" % (inst, lbl), "%s.%d" % (inst, lbl),
                           "ASSEMBLY.%d" % lbl]
            print("[extract] %s -> %s (node %d, instance %s)" % (nm, setname, lbl, inst))
    else:
        rp_names = list(meta.get("rps", {}).keys()) or ["RP_UP", "RP_LOW"]
        meta_labels = meta.get("rp_labels") or {}
        meta_insts = meta.get("rp_instances") or {}
        for idx, nm in enumerate(rp_names):
            fallback = meta_labels.get(nm, 900001 + idx)
            lbl = find_rp_label(asm, nm, fallback)
            inst = meta_insts.get(nm)
            keys = ["ASSEMBLY.%s.%d" % (inst, lbl)] if inst else []
            keys += ["%s.%d" % (inst, lbl)] if inst else []
            keys.append("ASSEMBLY.%d" % lbl)
            rp_keys[nm] = keys
            print("[extract] %s -> node %d (instance %s)" % (nm, lbl, inst))
    rp_names = list(rp_keys.keys())

    hist = extract_rp_histories(odb, rp_keys)

    # ---- P–δ 序列与单调性（2026-11-25 口径：力/位移提取点 = 加载点）----
    #   力控：加载点力 = 施加 ramp |force|·t（*Cload 处 RF2 恒 0；且稳定化
    #         阻尼会吃掉一部分载荷使支点反力低于施加值——反力不可作 P 与满载
    #         判据，LC2-AL-ENF 实测缺口 4.5%）。
    #   位移控：P = 加载点反力 |RF2|。
    #   支点/固定端反力保留在 history.csv 与 summary 作诊断（P_support_*）。
    def series(nm):
        return hist.get(nm, [])

    p_apply = meta.get("force") if meta.get("control") == "force" else None
    if mtype == "DCB":
        # A07：RP 顺序显式锁定（不再依赖 meta["rps"] 字典序——meta 由
        # builder 生成，键序一旦变更会把 up/low 对调、δ/P 全反号）：
        # δ = U2(RP_UP)（加载点；RP_LOW 全固定、旧差值口径与之等价）
        up_nm = "RP_UP" if "RP_UP" in rp_keys else rp_names[0]
        low_nm = "RP_LOW" if "RP_LOW" in rp_keys else rp_names[-1]
        print("[extract] DCB 历史序列：δ=U2(%s) 加载点，P=%s"
              % (up_nm, "施加 ramp |force|·t" if p_apply else "RF2(%s) 加载点反力" % up_nm))
        up = dict((r[0], r) for r in series(up_nm))
        low = dict((r[0], r) for r in series(low_nm))
        common = sorted(set(up.keys()) & set(low.keys()))
        deltas = [(t, up[t][1]) for t in common]
        if p_apply:                                          # 力控：施加 ramp
            p_rov = [(t, abs(p_apply) * t) for t in common]
        else:                                                # 位移控：加载点反力
            p_rov = [(t, abs(up[t][2])) for t in common]
        p_diag = [(t, abs(low[t][2])) for t in common]       # 诊断：RP_LOW 固定端反力
    else:
        ld = dict((r[0], r) for r in series("LOAD"))
        sl = dict((r[0], r) for r in series("SUP_L"))
        sr = dict((r[0], r) for r in series("SUP_R"))
        common = sorted(set(ld.keys()) & set(sl.keys()) & set(sr.keys()))
        deltas = [(t, ld[t][1]) for t in common]             # 加载节点下压位移
        if p_apply:                                          # 力控：施加 ramp
            p_rov = [(t, abs(p_apply) * t) for t in common]
        else:                                                # 位移控：加载点反力
            p_rov = [(t, abs(ld[t][2])) for t in common]
        p_diag = [(t, abs(sl[t][2]) + abs(sr[t][2]))         # 诊断：两支点反力之和
                  for t in common]
    p_diag_final = p_diag[-1][1] if p_diag else None
    p_diag_peak = max([p for _t, p in p_diag]) if p_diag else None

    delta_final = deltas[-1][1] if deltas else None
    peak_p = max([abs(p) for _t, p in p_rov]) if p_rov else None

    monotonic = True
    t_dmax, dmax = None, None
    prev = None
    for t, d in deltas:
        ad = abs(d)
        if dmax is None or ad > dmax:
            dmax, t_dmax = ad, t
        if prev is not None and ad < abs(prev) * (1.0 - 1e-6):
            monotonic = False
        prev = d

    # 力控满载判定：加载 ramp 走完（t_final ≥ 0.98 总步长）——P 即施加值×t，
    # "满载" 等价于求解完成整个加载步；支点反力缺口（稳定化耗能占比）进诊断
    # 字段 P_dev/P_support_*，不再作为满载判据。
    reached = True
    if p_apply:
        reached = bool(common) and common[-1] >= 0.98
    if not reached:
        note = u"未达满载：加载步止于 t=%.3g/1.0（求解中断/收敛失败），Gc 取最终帧" \
               % (common[-1] if common else 0.0)
    elif not monotonic:
        note = u"P–δ 非单调（|δ| 于 t=%g 回落）：Gc 取最终帧，另记录最大|δ|帧 G" % t_dmax
    else:
        note = u"加载单调且达满载，Gc 取最终帧"
    print("[extract] " + note)

    rows, profile, n_front = extract_frames(odb, meta)
    if not rows:
        raise RuntimeError("ODB 中无有效帧（无 U 场输出）")
    last = rows[-1]

    # ---- Gc（单点峰值法）：峰值帧沿绑定前沿 max + 位置校核（±1dx）----
    tip_x = float(meta["tip_x"])
    dx = float(meta["dx"])
    en_zero = not any((r["gi_enr"] or 0.0) or (r["gii_enr"] or 0.0) for r in rows)
    gc_enr = last["gii_enr_max"] if mtype == "ENF" else last["gi_enr_max"]
    gc_enr_x = last["gii_enr_x"] if mtype == "ENF" else last["gi_enr_x"]
    gc_vcct = last["gii_vcct_max"] if mtype == "ENF" else last["gi_vcct_max"]
    gc_vcct_x = last["gii_vcct_x"] if mtype == "ENF" else last["gi_vcct_x"]
    if en_zero:
        gc, gc_x, gc_src = gc_vcct, gc_vcct_x, "VCCT(closure)"
    else:
        gc, gc_x, gc_src = gc_enr, gc_enr_x, "ENRRT"
    front_ok = gc_x is not None and abs(gc_x - tip_x) <= 1.0 * dx + 1e-4
    # 非单调：最大|δ|帧的主导模式 G（同一来源）
    gc_dmax = None
    if not monotonic and t_dmax is not None:
        best = min(rows, key=lambda r: abs(r["t"] - t_dmax))
        gc_dmax = best["gii_enr_max" if not en_zero and mtype == "ENF"
                       else "gi_enr_max"] if not en_zero else \
                      (best["gii_vcct_max"] if mtype == "ENF" else best["gi_vcct_max"])
    # ENF 的 GI/GII 比值（仅记录，不判据；与 Gc 同帧同来源）
    # A07：分子必须取 GI 分量（旧实现误用 gc_enr=GII 峰值当分子，恒 ≈1.0，
    # 模态比记录失效）
    ratio = None
    if mtype == "ENF":
        gi_p = last["gi_enr_max"] if not en_zero else last["gi_vcct_max"]
        if gi_p and gc:
            ratio = gi_p / gc

    # ---- history 宽表 ----
    with open(prefix + "_history.csv", "w") as f:
        cols = ["time"]
        for nm in rp_names:
            cols += ["U2_" + nm, "RF2_" + nm]
        f.write(",".join(cols) + "\n")
        times = set()
        for nm in rp_names:
            for row in hist.get(nm, []):
                times.add(row[0])
        for t in sorted(times):
            vals = [t]
            for nm in rp_names:
                got = dict((row[0], row) for row in hist.get(nm, []))
                row = got.get(t)
                vals += [row[1] if row else "", row[2] if row else ""]
            f.write(",".join("%.8g" % v if v != "" else "" for v in vals) + "\n")

    # ---- G 输出（裂尖窗口值 + 沿前沿 max，ENRRT 与手工闭合并列）----
    with open(prefix + "_g.csv", "w") as f:
        f.write("time,GI_ENRRT,GII_ENRRT,GI_VCCT,GII_VCCT,"
                "GI_ENRRT_front_max,GI_ENRRT_front_x,"
                "GII_ENRRT_front_max,GII_ENRRT_front_x,"
                "GI_VCCT_front_max,GI_VCCT_front_x,"
                "GII_VCCT_front_max,GII_VCCT_front_x\n")
        for r in rows:
            f.write(",".join([_fmt(r["t"]), _fmt(r["gi_enr"]), _fmt(r["gii_enr"]),
                              _fmt(r["gi_vcct"]), _fmt(r["gii_vcct"]),
                              _fmt(r["gi_enr_max"]), _fmt(r["gi_enr_x"]),
                              _fmt(r["gii_enr_max"]), _fmt(r["gii_enr_x"]),
                              _fmt(r["gi_vcct_max"]), _fmt(r["gi_vcct_x"]),
                              _fmt(r["gii_vcct_max"]), _fmt(r["gii_vcct_x"])]) + "\n")

    # ---- 最终帧沿绑定前沿的 G 分布（Gc 单点峰值法的取值依据）----
    if profile:
        with open(prefix + "_g_profile.csv", "w") as f:
            f.write("time,x,GI_ENRRT,GII_ENRRT,GI_VCCT,GII_VCCT,G_total,dominant\n")
            for x4, gei, geii, gv, gvii in sorted(profile[1], key=lambda r: r[0]):
                gi = gv if gei is None else gei
                gii = gvii if geii is None else geii
                tot = (gi or 0.0) + (gii or 0.0)
                dom_s = "-" if (gi == 0 and gii == 0) \
                    else ("GI" if gi >= gii else "GII")
                f.write("%.6g,%.6g,%s,%s,%s,%s,%s,%s\n"
                        % (profile[0], x4, _fmt(gei), _fmt(geii),
                           _fmt(gv), _fmt(gvii), _fmt(tot), dom_s))

    # ---- 汇总 ----
    v_gi = [r["gi_vcct"] for r in rows if r["gi_vcct"] is not None]
    v_gii = [r["gii_vcct"] for r in rows if r["gii_vcct"] is not None]
    vcct_gi_last = v_gi[-1] if v_gi else None
    vcct_gii_last = v_gii[-1] if v_gii else None
    vcct_tot_last = (None if vcct_gi_last is None and vcct_gii_last is None
                     else (vcct_gi_last or 0.0) + (vcct_gii_last or 0.0))
    g_final = last["gii_vcct" if mtype == "ENF" else "gi_vcct"] if en_zero else \
        last["gii_enr" if mtype == "ENF" else "gi_enr"]
    p_dev = ((abs(p_diag_final - abs(p_apply)) / abs(p_apply))
             if (p_apply and p_diag_final is not None) else None)
    summary = {
        "odb": os.path.basename(odb_path),
        "job": meta.get("name"),
        "type": mtype,
        "tip_x": tip_x, "a0": meta.get("a0"),
        "n_front_nodes": n_front,
        "n_history_points": len(deltas),
        "delta_final": delta_final,
        "peak_abs_P": peak_p,               # N/mm（单位宽度，加载点口径：力控=
                                            #   施加 ramp，位移控=加载点反力）
        "P_apply": abs(p_apply) if p_apply else None,
        "P_dev": p_dev,                     # 诊断：|支点/固定端反力-施加|/施加
                                            #   （稳定化阻尼耗能占比，不作判据）
        "P_support_peak": p_diag_peak,      # 诊断：支点/固定端反力峰值
        "P_support_final": p_diag_final,    # 诊断：支点/固定端反力终值
        "P_source": ("ramp(load point)" if p_apply else "RF2(load point)"),
        "monotonic": monotonic,
        "reached_full_load": reached,
        "frame_note": note,
        "G_tip_final": g_final,             # 裂尖窗口值（兼容旧口径）
        "Gc": gc,                           # 峰值帧沿绑定前沿 max（主导模式）
        "Gc_source": gc_src,
        "Gc_x": gc_x,
        "front_x_expected": tip_x,
        "front_check": "ok(±1dx)" if front_ok else "off-front",
        "Gc_ENRRT_max": gc_enr, "Gc_ENRRT_x": gc_enr_x,
        "Gc_VCCT_max": gc_vcct, "Gc_VCCT_x": gc_vcct_x,
        "Gc_at_delta_max": gc_dmax,         # 非单调时最大|δ|帧的 G
        "GII_over_GI": ratio,               # ENF 仅记录
        "G_vcct_I_final": vcct_gi_last,
        "G_vcct_II_final": vcct_gii_last,
        "G_vcct_total_final": vcct_tot_last,
        "G_variable": "VCCT(closure)" if en_zero else "ENRRT(11=GI,12=GII)",
        "n_g_frames": len(rows),
        "rps": meta.get("rps"),
    }
    # py2 编码三重保险（json 编码器拼接 str/unicode 混合块时按 ascii 解码会崩）：
    # ① 所有值先经 to_unicode_obj 统一成 unicode；② py2 先 dumps 再显式
    # utf-8 编码写入（文件对象隐式编码同样会崩）；③ py3 走 encoding="utf-8"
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
