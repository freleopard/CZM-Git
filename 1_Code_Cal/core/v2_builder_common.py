# -*- coding: utf-8 -*-
r"""V2 两个 INP 生成器的公共内核（网格 / 材料卡 / 输出小工具的唯一实现）。

背景：V1 的 `CZM_V4/czm_v3_builder.py` 与 `VCCT/vcct_builder.py` 是复制关系
（`_build_arm` 113 行、`_region_spans`、`_columns`、材料卡解析等逐字相同）。
V2 起把这些与"界面处理"无关的纯算法集中到本模块，两个 builder 只保留各自的
INP 关键字写法（CZM：内聚接触；VCCT：绑定 + *Debond），保证

  · 网格规则永远同源（改一处，两侧同步）；
  · 材料卡解析/数值写出同源（避免一侧修了尾点问题、另一侧漏修）。

★ V2 网格口径（2026-11-25 新体系人工确认规则）：
  Y 向  AD（界面胶层）默认 3 层；其他材料默认 5 层（stack 表 n_layers_y
        显式值优先，空 = 按材料默认）。
  X 向  两档分段表（由 v2_cases 按几何现算）：带胶区段 dx = 5×最薄层单元高
        （x/y = 5）；无胶区段 dx = 2×带胶区段（= 10×最薄层单元高）。
        硬点（裂尖 x_bond / 裂尖放松段末端 / 网格过渡点 / 加载·约束点与加载区
        边界 / 支点）精确落点；上/下臂共用同一组列位 → 全模型共节点，无 *Tie。
"""

import math

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
EPS = 1e-9
MIN_NY = 3          # 自动分层（无 n_y 的层，仅 V1 均匀网格回退时使用）的最少层数
MIN_CHUNK = 8       # 每行 Nset/Elset 最大条目数
X_RATIO_CORE = 5.0  # 核心区 厚:长 = 1:5（改 5.0 即 1:5 口径）
X_RATIO_FAR = 20.0   # 非核心区 厚:长 = 1:20
X_CORE_BY_TYPE = {   # 核心区 x 范围 mm（覆盖开裂路径 + 裂尖 + 加载/支撑辐射区）
    # DCB：历史收敛轮次 CSDMG 前沿位置 + 起裂前沿 → 核心区覆盖潜在扩展路径
    #      + 起裂/加载端，其余 1:20 放大（数值随新几何更新【占位】）
    "DCB": (20.0, 78.0),
    # ENF：跨距（支撑/加载辊轴接触应力区）+ 裂尖与扩展余量（同上【占位】）
    "ENF": (15.0, 85.0),
}


# ---------------------------------------------------------------------------
# 层定义（★ Y 向层数规则唯一实现）
# ---------------------------------------------------------------------------
def layer_n_y(mat, t_mm):
    """Y 向网格层数规则（2026-11-25 人工确认）：AD（胶）默认 3 层，其他默认 5 层。

    stack 表 n_layers_y 显式值优先；本函数只提供"空值时的材料默认"。
    """
    mat = str(mat).upper()
    return 3 if mat == "AD" else 5


def std_layer(mat, t_mm):
    """标准层定义（n_y 由 layer_n_y 给出）：builder 的基准叠层模板用。"""
    t = float(t_mm)
    return {"mat": str(mat).upper(), "t": t, "n_y": layer_n_y(mat, t)}


def thin_layer(cfg):
    """模型内最薄层厚度（mm）= min(t/n_y)——V2 按"最薄层"确定 X 向尺寸。

    上/下臂所有分区、所有层都参与取 min（当前叠层 = 下臂 CU 3.333 μm），
    换胶/干湿叠层厚度变化时自动跟随，不需要改代码常量。
    """
    thins = []
    for arm in (cfg.get("upper"), cfg.get("lower")):
        for reg in (arm or {}).get("regions", []):
            for ly in reg.get("layers", []):
                n = int(ly.get("n_y") or 0)
                if n > 0:
                    thins.append(float(ly["t"]) / n)
    if not thins:
        raise ValueError("V2 网格需要显式 n_y 的层定义（缺 n_y 无法确定最薄层）")
    return min(thins)


# ---------------------------------------------------------------------------
# Y 向：分区叠层 → 材料区间
# ---------------------------------------------------------------------------
def region_spans(layers, dx, y0=0.0):
    """一个分区自 y = y0 起铺层的材料区间 [(d0, d1, mat), ...]。

    显式 n_y 的层按 n_y 细分（V2 全部层走这条）；无 n_y 的层按 dy = dx/ratio
    自动分层（仅 V1 均匀网格回退算例会用到），n = max(MIN_NY, ceil(t/dy)) 后
    取 dy = t/n 保证层厚守恒。
    y0 > 0 表示该分区自界面上方 y0 处起铺（用于形成缺失层缺口，如裂缝段无 AD）。
    """
    spans = []
    bounds = [float(y0)]
    for ly in layers:
        t = float(ly["t"])
        mat = ly["mat"]
        n_y = ly.get("n_y")
        if n_y:
            n = max(1, int(n_y))              # V2：显式层数按给定值（PI_U 允许 2 层）
            dy = t / n
        else:
            dy = dx / float(ly.get("ratio", 10.0))
            n = max(MIN_NY, int(math.ceil(t / dy - 1e-9)))
            dy = t / n                       # 层厚守恒（否则 n*dy != t）

        base = len(bounds) - 1
        for _ in range(n):
            bounds.append(bounds[-1] + dy)
        spans.extend((bounds[base + k], bounds[base + 1 + k], mat) for k in range(n))
    return spans


def union_levels(regions):
    """各分区层厚边界的并集（升序、去重）→ 臂内的 y 层行位。"""
    lv = []
    for reg in regions:
        for d0, d1, _m in reg["spans"]:
            lv.extend([d0, d1])
    lv = sorted(set(lv))
    merged = [lv[0]]
    for v in lv[1:]:
        if v - merged[-1] > EPS:
            merged.append(v)
    return merged


# ---------------------------------------------------------------------------
# X 向：列位
# ---------------------------------------------------------------------------
def columns_uniform(cfg, dx):
    """x 向列位（V1 均匀网格口径）：均匀网格 + 硬点就近吸附。

    仅用于 _dx_override（V1 同网格对照算例）；V2 正式网格见 columns_v2。
    """
    L = cfg["L"]
    n = int(round(L / dx))
    idx_set = {0, n}
    hard = [cfg["x_bond"], cfg["x_load"], cfg["x_load"] - cfg.get("w_load", 0) / 2.0]
    if cfg["type"] == "ENF":
        hard += [cfg["x_support_L"], cfg["x_support_R"]]
    for hp in hard:
        idx_set.add(min(max(int(round(hp / dx)), 0), n))
    return [i * dx for i in range(n + 1)], sorted(idx_set)


def hard_keys(cfg):
    """必须精确落在列位上的硬点 x（mm）：裂尖 x_bond / 裂尖放松段末端
    （x_bond 向粘接段内偏移 _relax_len = geometry.tip_len）/ 网格过渡点
    （x_bond 向粘接段内偏移 _mesh_relax = geometry.relax_len）/ 加载·约束点
    与加载区边界 / 支点。返回裁剪到 [0, L] 的升序列表。"""
    L = float(cfg["L"])
    x_bond = float(cfg["x_bond"])
    keys = {0.0, L, x_bond, float(cfg["x_load"])}
    # 粘接段朝向（v2_cases 注入；DCB 恒 left）：放松/过渡硬点向粘接段内偏移
    inward = 1.0 if cfg.get("_bond_side", "left") == "right" else -1.0
    for rk in ("_relax_len", "_mesh_relax"):
        r = cfg.get(rk)
        if r:
            keys.add(x_bond + inward * float(r))
    w = float(cfg.get("w_load", 0.0) or 0.0)
    if w > 0:
        keys.add(float(cfg["x_load"]) - 0.5 * w)
        keys.add(float(cfg["x_load"]) + 0.5 * w)
    x_fix = cfg.get("x_fix")
    if x_fix is not None and abs(float(x_fix) - float(cfg["x_load"])) > EPS:
        keys.add(float(x_fix))
        if w > 0:
            keys.add(float(x_fix) - 0.5 * w)
            keys.add(float(x_fix) + 0.5 * w)
    for kname in ("x_support_L", "x_support_R"):
        if cfg.get(kname) is not None:
            keys.add(float(cfg[kname]))
    return sorted(k for k in keys if -EPS <= k <= L + EPS)


def columns_v2(cfg, dx_core, dx_far, core):
    """★ V2 分区列位（共节点）：核心区 dx_core、非核心区 dx_far，硬点精确落点。

    分段规则：以核心区边界 + 全部硬点为分段节点，段内等分 n = ceil(L_seg/dx)：
      · 每个硬点都精确落在列位上（V1 用 round 吸附，硬点可能偏移）；
      · 段内 dx ≤ 目标值（厚长比不超过 1:10 / 1:20）；
      · 上/下臂共用同一组列位 → 全模型共节点，无需 *Tie。
    返回 (cols, hard_idx)。
    """
    L = float(cfg["L"])
    xc0 = min(max(float(core[0]), 0.0), L)
    xc1 = min(max(float(core[1]), xc0), L)
    keys = sorted(set(hard_keys(cfg)) | {0.0, L, xc0, xc1})

    knots = []
    for k in keys:
        k = min(max(k, 0.0), L)
        if not knots or k - knots[-1] > EPS:
            knots.append(k)
    if knots[-1] < L - EPS:
        knots.append(L)

    cols = [knots[0]]
    for a, b in zip(knots[:-1], knots[1:]):
        in_core = (a >= xc0 - EPS) and (b <= xc1 + EPS)
        h = dx_core if in_core else dx_far
        n = max(1, int(math.ceil((b - a) / h - 1e-9)))
        for i in range(1, n + 1):
            cols.append(a + (b - a) * i / n)

    hard_idx = sorted({min(range(len(cols)), key=lambda k: abs(cols[k] - hp))
                       for hp in hard_keys(cfg)})
    return cols, hard_idx


def bands_columns(cfg, bands):
    """★ V2 分段表列位（SA 方案机制）。

    bands = [(x0, x1, ratio), ...]，ratio → dx = t_min × ratio（厚:长 = 1:ratio）。
    要求 bands 连续覆盖 [0, L]。分段边界 ∪ 全部硬点都是分段节点，段内按
    中点所属 band 的比例等分 → 硬点精确落点、上下臂共节点、段内 dx ≤ 目标值。
    返回 (cols, hard_idx)，与 columns_v2 同构。
    """
    L = float(cfg["L"])
    bb = sorted((float(x0), float(x1), float(r)) for x0, x1, r in bands)
    if abs(bb[0][0]) > EPS or abs(bb[-1][1] - L) > EPS:
        raise ValueError("x_bands 未覆盖 [0, L]：%r（L=%g）" % (bands, L))
    for (a0, a1, _), (b0, b1, _) in zip(bb[:-1], bb[1:]):
        if abs(a1 - b0) > EPS or b1 <= b0 + EPS:
            raise ValueError("x_bands 分段不连续/倒置：%r" % (bands,))

    def ratio_at(x):
        for x0, x1, r in bb:
            if x0 - EPS <= x <= x1 + EPS:
                return r
        raise ValueError("x=%g 不在任何 band 内" % x)

    keys = sorted(set(hard_keys(cfg))
                  | {b[0] for b in bb} | {b[1] for b in bb})
    knots = []
    for k in keys:
        k = min(max(k, 0.0), L)
        if not knots or k - knots[-1] > EPS:
            knots.append(k)
    if knots[-1] < L - EPS:
        knots.append(L)

    tmin = thin_layer(cfg)
    cols = [knots[0]]
    for a, b in zip(knots[:-1], knots[1:]):
        h = tmin * ratio_at(0.5 * (a + b))
        n = max(1, int(math.ceil((b - a) / h - 1e-9)))
        for i in range(1, n + 1):
            cols.append(a + (b - a) * i / n)

    hard_idx = sorted({min(range(len(cols)), key=lambda k: abs(cols[k] - hp))
                       for hp in hard_keys(cfg)})
    return cols, hard_idx


# ---------------------------------------------------------------------------
# 臂网格（节点/单元/面集）
# ---------------------------------------------------------------------------
def build_arm(arm, cfg, dx, cols, upper):
    """生成一个臂。upper=True 上臂（界面 y=0 向上），False 下臂（向下）。

    上臂按 x 分区铺层：粘接段自 y=0 起（AD 贴界面），裂缝段自 y=y0 起
    （y0 = 该分区缺失层的总厚，如 AD 15 μm）。于是裂缝段只在界面侧空出缺口，
    PI 及以上各层位置与粘接段完全对齐（顶面齐平，不产生交错行）。
    某分区在某高度无材料 → 该单元不生成，其孤立节点随后删除。
    """
    regions = []
    for reg in arm["regions"]:
        y0 = float(reg.get("y0", 0.0))
        spans = region_spans(reg["layers"], dx, y0)
        regions.append({"x0": float(reg["x"][0]), "x1": float(reg["x"][1]),
                        "y0": y0, "spans": spans, "H": spans[-1][1]})
    levels = union_levels(regions)
    n_lev = len(levels)
    ncols = len(cols)

    nodes = []
    nid_of = {}
    nid = 1
    for j in range(n_lev):
        for i in range(ncols):
            d = levels[j]
            y = d if upper else -d
            nodes.append((cols[i], y))
            nid_of[(j, i)] = nid
            nid += 1

    def region_of(x):
        for r in regions:
            if r["x0"] - EPS <= x < r["x1"] - EPS:
                return r
        return regions[-1]

    def material_at(reg, d):
        for d0, d1, mat in reg["spans"]:
            if d0 - 1e-12 <= d < d1 - 1e-12:
                return mat
        return None                                        # 该分区此高度无材料（缺口）

    elements = []       # (n1, n2, n3, n4, mat)，逆时针
    elem_grid = {}      # (j, i) -> 单元号（1 起），用于构造面/集
    for j in range(n_lev - 1):
        d_mid = 0.5 * (levels[j] + levels[j + 1])
        for i in range(ncols - 1):
            x_mid = 0.5 * (cols[i] + cols[i + 1])
            reg = region_of(x_mid)
            mat = material_at(reg, d_mid)
            if mat is None:
                continue                                   # 缺口：不生成单元
            if upper:
                # 上臂：j 向上增长；逆时针 (j,i)->(j,i+1)->(j+1,i+1)->(j+1,i)
                conn = (nid_of[(j, i)], nid_of[(j, i + 1)],
                        nid_of[(j + 1, i + 1)], nid_of[(j + 1, i)])
            else:
                # 下臂：j 向下增长；逆时针 (j+1,i)->(j+1,i+1)->(j,i+1)->(j,i)
                conn = (nid_of[(j + 1, i)], nid_of[(j + 1, i + 1)],
                        nid_of[(j, i + 1)], nid_of[(j, i)])
            elements.append((conn[0], conn[1], conn[2], conn[3], mat))
            elem_grid[(j, i)] = len(elements)

    # 删除未被单元使用的节点（缺口区域），压缩编号
    used = set()
    for e in elements:
        used.update(e[:4])
    remap = {}
    kept = []
    for lbl, xy in enumerate(nodes, start=1):
        if lbl in used:
            remap[lbl] = len(kept) + 1
            kept.append(xy)
    nodes = kept
    elements = [(remap[e[0]], remap[e[1]], remap[e[2]], remap[e[3]], e[4]) for e in elements]

    def row_nodes(j):
        return [remap[nid_of[(j, i)]] for i in range(ncols) if nid_of[(j, i)] in remap]

    def col_nodes(i):
        return [remap[nid_of[(j, i)]] for j in range(n_lev) if nid_of[(j, i)] in remap]

    j_outer = max(j for (j, _i) in elem_grid)
    # 朝界面一侧的自由面：该行单元下方（更靠界面）无单元（界面行或缺口底面）
    iface_ids = sorted(eid for (j, i), eid in elem_grid.items() if (j - 1, i) not in elem_grid)
    outer_ids = [elem_grid[(j_outer, i)] for i in range(ncols - 1) if (j_outer, i) in elem_grid]

    nsets = {
        "ALL": list(range(1, len(nodes) + 1)),
        "IF_NODES": row_nodes(0),                          # 界面行节点（实际连接的）
        "OUTER_NODES": row_nodes(n_lev - 1),
        "START_NODES": col_nodes(0),                       # 端部（x=0）列节点
        "END_NODES": col_nodes(ncols - 1),                 # 端部（x=L）列节点，ENF 水平定位用
    }

    elsets = {"IFACE_ELS": iface_ids, "OUT_ELS": outer_ids}
    if cfg["type"] == "DCB":
        x0 = cfg["x_load"] - cfg["w_load"] / 2.0
        x1 = cfg["x_load"] + cfg["w_load"] / 2.0
        elsets["LOAD_ELS"] = [elem_grid[(j_outer, i)] for i in range(ncols - 1)
                              if (j_outer, i) in elem_grid
                              and x0 - 1e-9 <= 0.5 * (cols[i] + cols[i + 1]) <= x1 + 1e-9]
        x_fix = cfg.get("x_fix")
        if x_fix is not None and abs(float(x_fix) - float(cfg["x_load"])) > EPS:
            fx = float(x_fix)
            elsets["FIX_ELS"] = [elem_grid[(j_outer, i)] for i in range(ncols - 1)
                                 if (j_outer, i) in elem_grid
                                 and fx - 0.5 * cfg["w_load"] - 1e-9
                                 <= 0.5 * (cols[i] + cols[i + 1])
                                 <= fx + 0.5 * cfg["w_load"] + 1e-9]
    for m in sorted({e[4] for e in elements}):
        elsets["MAT_" + m] = [k + 1 for k, e in enumerate(elements) if e[4] == m]

    iface_face = "S1" if upper else "S3"                   # 朝界面的一侧
    outer_face = "S3" if upper else "S1"                   # 最外侧面
    return {
        "nodes": nodes, "elements": elements, "nsets": nsets, "elsets": elsets,
        "levels": levels, "ncols": ncols, "n_lev": n_lev,
        "H": max(r["H"] for r in regions),
        "iface_el_ids": elsets["IFACE_ELS"], "iface_face": iface_face,
        "outer_el_ids": elsets["OUT_ELS"], "outer_face": outer_face,
    }


def outer_node_at(arm, x_target):
    """最接近 x_target 的一列的外侧面（下臂底面 / 上臂顶面）节点号。"""
    lbls = arm["nsets"]["OUTER_NODES"]
    xs = [arm["nodes"][l - 1][0] for l in lbls]
    return lbls[min(range(len(xs)), key=lambda k: abs(xs[k] - x_target))]


# ---------------------------------------------------------------------------
# INP 输出小工具
# ---------------------------------------------------------------------------
def emit_chunk(ap, labels):
    for s in range(0, len(labels), MIN_CHUNK):
        ap(", ".join("%d" % v for v in labels[s:s + MIN_CHUNK]))


def emit_elset(ap, name, ids):
    """单元集：连续编号用 generate 压缩，跨段（如缺口两侧的接触面）逐行列出。"""
    ids = sorted(ids)
    if len(ids) >= 3 and ids[-1] - ids[0] == len(ids) - 1:
        ap("*Elset, elset=%s, generate" % name)
        ap("%8d, %8d,      1" % (ids[0], ids[-1]))
    else:
        ap("*Elset, elset=%s" % name)
        emit_chunk(ap, ids)


def write_model_files(cfg, text, meta, out_dir):
    """写 INP + meta.json，返回 (inp_path, meta)。"""
    import json
    import os
    if not os.path.isdir(out_dir):
        os.makedirs(out_dir)
    inp_path = os.path.join(out_dir, cfg["name"] + ".inp")
    with open(inp_path, "w", encoding="utf-8") as f:
        f.write(text)
    with open(os.path.join(out_dir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2, ensure_ascii=False)
    return inp_path, meta


# ---------------------------------------------------------------------------
# 数值与材料卡
# ---------------------------------------------------------------------------
def num(tok):
    """卡内数值容错解析：兼容尾点多写一位的 '142913.31.' 写法。"""
    return float(tok.strip().rstrip("."))


def inp_num(v):
    """INP 材料参数写出（整数写 "1332."，小数写 "446.006"，不带尾点）。

    历史写法 "%g." 只在值为整数时合法；小数（结构胶低温 1993.11 / 高温 446.006）
    会写出 "1993.11."，Abaqus 视为非法 → 输入文件预处理器 4 个 FATAL ERROR
    （历史批次实测）。
    """
    s = "%g" % v
    return s if ("." in s or "e" in s.lower()) else s + "."


def card_lines(path):
    """材料卡含中文注释（μm 等）：utf-8 优先，失败退 gb18030，最后 replace 兜底。"""
    with open(path, "rb") as f:
        data = f.read()
    for enc in ("utf-8", "gb18030"):
        try:
            return data.decode(enc).splitlines()
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace").splitlines()


def parse_material_card(path, required, log=None):
    """解析 Abaqus 材料卡 *Material/*Elastic/*Density，返回 {name: {E,nu,rho}}。

    缺少任一 required 的 *Elastic 定义 → 直接抛错（程序内不保留任何兜底材料参数）。
    卡 3/卡 4（*Surface Interaction 起）不在本解析范围。
    """
    mats, cur, key = {}, None, None
    for raw in card_lines(path):
        line = raw.strip()
        if not line or line.startswith("**"):
            continue
        low = line.lower()
        if low.startswith("*material"):
            cur = line.split("=", 1)[1].split(",")[0].strip()
            mats[cur] = {}
            key = None
            continue
        if low.startswith("*surface interaction"):
            break                       # 后面是卡 3（CZM 界面参数），不属于体材
        if cur is None:
            continue
        if low.startswith("*elastic"):
            key = "elastic"
            continue
        if low.startswith("*density"):
            key = "density"
            continue
        if key == "elastic" and "E" not in mats[cur]:
            vals = [num(t) for t in line.split(",") if t.strip()]
            mats[cur]["E"], mats[cur]["nu"] = vals[0], vals[1]
        elif key == "density" and "rho" not in mats[cur]:
            mats[cur]["rho"] = num(line.split(",")[0])
    missing = [n for n in required if n not in mats or "E" not in mats[n]]
    if missing:
        raise ValueError("材料卡缺少 *Elastic 定义: %s（%s）；程序无内置兜底材料参数，请补全材料卡"
                         % (", ".join(missing), path))
    if log:
        import os
        log("[material] 材料卡 %s：%s"
            % (os.path.basename(path),
               ", ".join("%s E=%g ν=%g" % (n, mats[n]["E"], mats[n]["nu"])
                         for n in sorted(mats))))
    return mats
