# -*- coding: utf-8 -*-
r"""V3 配置层：specimen_config.xlsx 的唯一读取实现（纯数据层，不依赖 Abaqus）。

取代旧 v2_cases 的基础信息表解析（AD-PI/AD-CU 分表 + Dry/Wet 双列）。
三张表契约见 文献案例定义.md §4 / config/_make_specimen_config.py：

  stack    case_id/layer_seq/mat_name/thickness_mm/n_layers_y —— 自下而上，
           mat_name == "AD" 的层为界面层（构建器硬约定）；
           n_layers_y 可空 = 网格默认层数（AD 3 层 / 其他 5 层）；
  geometry 宽表（2026-11-25 人工确认版）：每行一个 case_id，缺口驱动描述——
           缺口长度/位置（left/right，即无胶段）+ 裂尖长度（VCCT 设置参数）
           + DCB/ENF 加载·约束点位置（加载点默认顶面、约束点默认底面）；
           裂尖 x、胶接区、ENF 跨距由缺口与点位推出（见 v2_cases.apply_case_model）；
  cases    case_name/mode/case_id/test_file/gc_source/czm_init/mat_card。

对外接口：
  load_config(path) -> Config(stacks, geometry, cases)
  Config.get_case(name) / Config.geometry(case_id) / Config.stack(case_id)

约定与校验：
  · 每个案例的叠层必须恰有一层 AD（界面层）；
  · geometry 数值列必须可转 float（空 = None）；
  · notch_side_dcb/enf ∈ {left, right}（无胶段在试件哪端）；
  · cases.mode 对应的几何字段必须齐备（DCB：缺口+加载/约束点+耦合区宽；
    ENF：缺口+加载点+两支点）；
  · cases.case_name 唯一，mode ∈ {DCB, ENF}，case_id 必须在 stack/geometry 中存在。

运行 `python v2_config.py` 打印全部配置做自检。
"""

import os

from openpyxl import load_workbook


class ConfigError(ValueError):
    pass


GEOMETRY_KEYS = ("total_length", "width",
                 "notch_len_dcb", "notch_side_dcb", "notch_len_enf",
                 "notch_side_enf", "tip_len",
                 "dcb_load_x", "dcb_fix_x", "dcb_load_w",
                 "enf_load_x", "enf_fix1_x", "enf_fix2_x",
                 "relax_len")
NOTCH_SIDES = ("left", "right")
# 各工况模式必需的 geometry 字段（齐备性校验，缺 = 配置错误不静默）
MODE_REQUIRED_KEYS = {
    "DCB": ("notch_len_dcb", "notch_side_dcb", "dcb_load_x", "dcb_fix_x", "dcb_load_w"),
    "ENF": ("notch_len_enf", "notch_side_enf", "enf_load_x", "enf_fix1_x", "enf_fix2_x"),
}
INTERFACE_MAT = "AD"          # 界面层材料名硬约定（与材料卡/构建器一致）
VALID_MODES = ("DCB", "ENF")


def default_n_y(mat):
    """n_layers_y 空值时的网格默认层数：AD（胶）3 层，其他 5 层
    （与 v2_builder_common.layer_n_y 同规则，此处独立实现保持数据层纯净）。"""
    return 3 if str(mat).upper() == INTERFACE_MAT else 5


class Config(object):
    def __init__(self, stacks, geometry, cases):
        self.stacks = stacks          # {case_id: [ {seq,mat,t,n_y}, ... ] 自下而上}
        self.geometry = geometry      # {case_id: {key: float|None}}
        self.cases = cases            # [ {name,mode,case_id,test_file,gc_source,czm_init,mat_card} ]

    # -- 查询 --------------------------------------------------------------
    def get_stack(self, case_id):
        try:
            return self.stacks[case_id]
        except KeyError:
            raise ConfigError("无案例 %r 的叠层配置" % case_id)

    def get_geometry(self, case_id):
        try:
            return self.geometry[case_id]
        except KeyError:
            raise ConfigError("无案例 %r 的几何配置" % case_id)

    def get_case(self, name):
        for c in self.cases:
            if c["name"] == name:
                return c
        raise ConfigError("工况 %r 不在配置表 cases 中" % name)

    def interface_layer(self, case_id):
        """界面层（AD）定义：{mat, t, n_y}；必须恰有一层。"""
        hits = [l for l in self.get_stack(case_id) if l["mat"] == INTERFACE_MAT]
        if len(hits) != 1:
            raise ConfigError("案例 %r 的叠层应有且仅有 1 层 %s，实际 %d 层"
                              % (case_id, INTERFACE_MAT, len(hits)))
        return hits[0]

    def arms(self, case_id):
        """按界面层切分上下臂：{lower: [...], interface: {...}, upper: [...]}（自界面起）。"""
        layers = self.get_stack(case_id)
        idx = [i for i, l in enumerate(layers) if l["mat"] == INTERFACE_MAT]
        if len(idx) != 1:
            raise ConfigError("案例 %r 界面层定位失败（%d 层 %s）"
                              % (case_id, INTERFACE_MAT, len(idx)))
        i = idx[0]
        return {"lower": list(reversed(layers[:i])),      # 界面起向下
                "interface": layers[i],
                "upper": list(reversed(layers[i + 1:]))}  # 界面起向上


def _sheet_rows(ws, expected_header):
    header = [str(c).strip() if c is not None else "" for c in next(ws.iter_rows(values_only=True))]
    missing = [h for h in expected_header if h not in header]
    if missing:
        raise ConfigError("表 %r 缺列 %s（实际表头 %s）" % (ws.title, missing, header))
    return header, [r for r in ws.iter_rows(values_only=True, min_row=2)
                    if any(v is not None and str(v).strip() for v in r)]


def _cell(row, header, key):
    return row[header.index(key)]


def load_config(path=None):
    path = path or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "config", "specimen_config.xlsx")
    if not os.path.isfile(path):
        raise FileNotFoundError("配置表不存在：%s（先运行 config/_make_specimen_config.py）" % path)
    wb = load_workbook(path, read_only=True, data_only=True)

    # -- stack -------------------------------------------------------------
    header, rows = _sheet_rows(wb["stack"],
                               ["case_id", "layer_seq", "mat_name", "thickness_mm", "n_layers_y"])
    stacks = {}
    for r in rows:
        cid = str(_cell(r, header, "case_id")).strip()
        mat = str(_cell(r, header, "mat_name")).strip().upper()
        try:
            t = float(_cell(r, header, "thickness_mm"))
            ny_raw = _cell(r, header, "n_layers_y")
            ny = default_n_y(mat) if ny_raw is None else int(ny_raw)
            seq = int(_cell(r, header, "layer_seq"))
        except (TypeError, ValueError) as e:
            raise ConfigError("stack 表案例 %r 数值列无效：%s" % (cid, e))
        if t <= 0 or ny <= 0:
            raise ConfigError("stack 表案例 %r 层厚/层数必须为正" % cid)
        stacks.setdefault(cid, []).append({"seq": seq, "mat": mat, "t": t, "n_y": ny})
    for cid, layers in stacks.items():
        layers.sort(key=lambda l: l["seq"])
        seqs = [l["seq"] for l in layers]
        if seqs != list(range(1, len(layers) + 1)):
            raise ConfigError("案例 %r layer_seq 必须从 1 连续编号，实际 %s" % (cid, seqs))

    # -- geometry（宽表：每行一个 case_id，每列一个几何键）------------------
    header, rows = _sheet_rows(wb["geometry"], ["case_id"] + list(GEOMETRY_KEYS))
    geometry = {}
    for r in rows:
        cid = str(_cell(r, header, "case_id")).strip()
        g = geometry.setdefault(cid, {})
        for key in GEOMETRY_KEYS:
            v = _cell(r, header, key)
            if key.startswith("notch_side"):
                if v is not None and str(v).strip().lower() not in NOTCH_SIDES:
                    raise ConfigError("geometry 表案例 %r %s 无效（%r，应为 left/right）"
                                      % (cid, key, v))
                g[key] = None if v is None else str(v).strip().lower()
            else:
                g[key] = None if v is None else float(v)

    # -- cases -------------------------------------------------------------
    header, rows = _sheet_rows(wb["cases"],
                               ["case_name", "mode", "case_id", "test_file",
                                "gc_source", "czm_init", "mat_card"])
    cases, seen = [], set()
    for r in rows:
        name = str(_cell(r, header, "case_name")).strip()
        mode = str(_cell(r, header, "mode")).strip().upper()
        cid = str(_cell(r, header, "case_id")).strip()
        if name in seen:
            raise ConfigError("cases 表 case_name 重复：%r" % name)
        seen.add(name)
        if mode not in VALID_MODES:
            raise ConfigError("工况 %r mode 无效（%r）" % (name, mode))
        if cid not in stacks:
            raise ConfigError("工况 %r 引用了不存在的案例叠层 %r" % (name, cid))
        cases.append({"name": name, "mode": mode, "case_id": cid,
                      "test_file": str(_cell(r, header, "test_file")).strip(),
                      "gc_source": str(_cell(r, header, "gc_source") or "").strip(),
                      "czm_init": str(_cell(r, header, "czm_init") or "").strip(),
                      "mat_card": str(_cell(r, header, "mat_card") or "").strip()})

    cfg = Config(stacks, geometry, cases)
    # 全量校验：每个案例叠层/几何自洽；各工况模式所需几何字段必须齐备
    for cid in cfg.stacks:
        cfg.interface_layer(cid)
        cfg.arms(cid)
        cfg.get_geometry(cid)
    for c in cases:
        g = cfg.get_geometry(c["case_id"])
        missing = [k for k in MODE_REQUIRED_KEYS[c["mode"]] if g.get(k) is None]
        if missing:
            raise ConfigError("工况 %r（%s）geometry 表缺必填字段：%s"
                              % (c["name"], c["mode"], ", ".join(missing)))
    return cfg


def _selfcheck():
    cfg = load_config()
    print("案例：%s" % ", ".join(cfg.stacks))
    for c in cfg.cases:
        arms = cfg.arms(c["case_id"])
        g = cfg.get_geometry(c["case_id"])
        if c["mode"] == "DCB":
            nl, side = g["notch_len_dcb"], g["notch_side_dcb"]
        else:
            nl, side = g["notch_len_enf"], g["notch_side_enf"]
        x_tip = g["total_length"] - nl if side == "right" else nl
        print("%-14s mode=%-3s 界面t=%.4g 层  上臂%d层 下臂%d层  L=%s 缺口=%g/%s 裂尖=%g"
              % (c["name"], c["mode"], arms["interface"]["t"],
                 len(arms["upper"]), len(arms["lower"]),
                 g["total_length"], nl, side, x_tip))
    print("config 自检 OK")


if __name__ == "__main__":
    _selfcheck()
