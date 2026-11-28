# 界面断裂 CZM 参数标定流水线

> 二维模型采用 **CPE4R 平面应变单元**，按单位宽度比较载荷 **N/mm**；几何 mm、应力 MPa、断裂能 N/mm。

## 1. 项目简介

针对层间/胶接/键合界面在 I 型（DCB）与 II 型（ENF）载荷下的断裂行为，建立了一套**全自动 Abaqus 标定流水线**：

```
试验数据(xlsx) → VCCT 提取裂尖能量释放率（Gc 初值 + LEFM 护栏）
              → CZM 能量自洽反演（试验峰值为准绳，P∝√Gc 反演 Gc；强度 Tn/Ts 顺序反演）
              → 评价/报告/交付
```

核心特点：

- **VCCT + CZM 双阶段标定**：VCCT（绑定 + *Debond，力控制）提取本 FE 几何的裂尖 G，作为 CZM 的 Gc 初值与 LEFM 护栏；CZM（表面内聚接触，位移控制）以试验峰值为准绳**能量自洽反演 Gc**（实测缩放律 P_peak ∝ √Gc，单轮命中），并顺序反演内聚强度 Tn→Ts（定案依据见 `DECISIONS.md` §3）；
- **参数化 INP 生成器**：分区非均匀网格（裂缝路径 1:5 / 远场 1:10~1:100）、叠层任意配置、硬点精确落点，两个生成器（VCCT/CZM）共享同一公共内核；
- **批量化与自愈**：链式并行（每工况 VCCT→CZM 线程）、断点续算、跨进程工况锁、越峰即杀（peak-watch，砍掉峰后 ~70% 墙钟）；
- **统一评价器**：正式/宽判/候选/拒绝四级接受状态，网格与依赖一致性核对，快照式报告事务。

## 2. 文献案例体系

示例数据采用公开文献量级（合成 P–δ 曲线），三种材料/叠层/界面形式各一个案例，断裂能量级横跨三个数量级：

| 案例 | 体系 | 界面性质 | 参与标定 | 文献 |
|---|---|---|---|---|
| LC1 | CFRP 单向层合板 [0]46 | 层间 | **否**（2026-11-26 定案退出结果集，见 §4.3） | [R1] |
| LC2 | AA6082 铝合金 + 环氧胶层（胶 A/B 两变体） | 胶接 | 是（LC2-AL / LC2-ALB，DCB+ENF） | [R2] |
| LC3 | Si/PI 薄膜键合 | 微电子键合 | 是（DCB；混合模式为后续工作） | [R3] |

- [R1] Li et al., *Polymers*, 2026, 18(11):1366. DOI: 10.3390/polym18111366
- [R2] Viana, Campilho et al., *Frattura ed Integrità Strutturale*, 48 (2019) 286-303. DOI: 10.3221/IGF-ESIS.48.29
- [R3] Mei et al., *Micromachines*, 2026, 17(5):625. DOI: 10.3390/mi17050625

文献原文存 `文献案例/`；案例规格（几何/叠层/材料）见 `1_Code_Cal/config/specimen_config.xlsx`。

## 3. 模型展示（截图已入库 `docs/figures/`）

> 图片按整体图（试件全貌/受力布局）与细节图（裂尖/损伤前沿特写）两组组织，
> 下方每张图下方保留取图注释（数据来源 ODB/CAE 操作要点），便于复现与讲解。

### 3.1 整体图 ①：DCB 整体网格 — LC2-AL-DCB

![LC2-AL-DCB 整体网格（整体图）](docs/figures/fig-mesh-dcb-overview.png)

<!-- 截图提示：LC2-AL-DCB 收敛轮 ODB（1_Code_Cal_Result/CZM/CZM-LC2-AL-DCB-R8）或 INP 在 CAE mesh 模块。
未变形视图 + 单元边界；展示上/下臂叠层分区（铝臂 + 胶层 AD）、加载 RP 耦合区 [130,140]、预制缺口段；
白底 PNG 300dpi。 -->

### 3.2 整体图 ②：ENF 三点弯受力布局（Mises 云图）— LC2-AL-ENF

![LC2-AL-ENF 三点弯 Mises 云图（整体图）](docs/figures/fig-mises-enf-overview.png)

<!-- 截图提示：LC2-AL-ENF 收敛轮 ODB（CZM-LC2-AL-ENF-R5），Mises 云图 + 变形叠加；
展示两支点（x=20/120）、加载点（x=70）、粘接段（缺口在右）三点弯布局。 -->

### 3.3 细节图 ①：ENF 裂尖分区网格特写 — LC2-AL-ENF

![ENF 裂尖分区网格特写（细节图）](docs/figures/fig-mesh-enf-tip.png)

<!-- 截图提示：裂尖附近局部放大；展示三段分区——粘接段（内聚/绑定）、放松段（固定 relax 长度）、
预制裂缝段（贴合闭合接触），以及裂缝路径 1:5 细化网格 vs 远场的对比；可加注引导线。 -->

### 3.4 细节图 ②：VCCT 裂尖能量释放率场（ENRRT 云图）

![VCCT 裂尖 G 场 ENRRT 云图特写（细节图）](docs/figures/fig-vcct-enrrt.png)

<!-- 截图提示：VCCT 收敛轮 ODB（1_Code_Cal_Result/VCCT/<工况>/），取满载帧。
Contour 选 ENRRT11（GI）/ ENRRT12（GII）——绑定前沿上 G 接近 Gc 的区段即
扩展前沿（Gc 值见该工况 摘要/Gc_summary.csv）。展示预制裂缝自 a0 起的
G 场集中，可与 §3.3 同倍率取景形成"网格-场"对照。
（注：本模型的 *Contact Output 只请求了 CDISP/CSTRESS/ENRRT——debond 进度
变量 DBSF 未写入 ODB、单元 STATUS 对表面 debond 恒为 1，故不以二者取图；
扩展判据的定量叙事改由 §4.3 ④ 的 G 加载史曲线承担。） -->

### 3.5 细节图 ③：CZM 内聚损伤前沿（CSDMG 云图特写）

![CZM 损伤前沿 CSDMG 云图特写（细节图）](docs/figures/fig-czm-csdmg.png)

<!-- 截图提示：CZM 收敛轮 ODB，Contour 选 CSDMG（表面内聚接触的标量刚度退化，
0=完好 1=完全失效；★ 本模型无内聚单元，SDEG 不存在——提取层的损伤前沿
CSDMG_x 即来自该场），取峰值后帧；粘接段损伤扩展前沿特写。
可另开 CSMAXSCRT（>1 起裂准则）作对照；变形放大系数按几何比例取（细长试件 2~5 倍）。 -->

### 3.6 本构示意（matplotlib 自绘，非截图）

![双线性内聚本构示意（LC2 标定值）](docs/figures/fig-constitutive.png)

<!-- 自绘脚本：.make_figures.py（仓库根，可复跑）；T–δ 双线性本构：
δ0 = Tc/K 起裂、δf = 2Gc/Tc 失效、面积 = Gc；DCB (Tn=8.792, GcI=0.601)
与 ENF (Ts=36.6, GcII=1.118) 两组并排，配色 #4C72B0/#55A868。 -->

#### 截图统一操作要点（Abaqus/CAE）

- 白底：View → Graphics Options → Background 设白色，隐藏视图标题/三元组；
- 网格视图：Common Plot Options → Deformed Shape = Uniform；需对比变形时勾选 Undeformed Shape 叠加；
- 云图：Result → Contour Options，CZM 选 CSDMG（表面内聚损伤，SDEG 仅存在于内聚单元模型），VCCT 选 ENRRT11/ENRRT12（GI/GII 裂尖 G 场）；图例字号调大便于缩放阅读；
- 导出：File → Print → PNG（300 dpi），或 Viewport → Copy Image 后另存。

## 4. 结果展示

### 4.1 标定结果一览（数据源：`1_Code_Cal_Result/V2_summary.csv`）

| 工况 | VCCT Gc 初值 | CZM Gc（能量反演） | 标定强度 (MPa) | CZM 峰值 P | 试验目标 P | 偏差 |
|---|---|---|---|---|---|---|
| LC2-AL-DCB | 0.79415 | **0.600977** | Tn=8.792 | 7.393 | 7.288 | **+1.44%** |
| LC2-AL-ENF | 0.482718 | **1.11776** | Ts=36.6 | 74.318 | 77.257 | **+3.80%** |
| LC2-ALB-DCB | 0.338767 | **0.256584** | Tn=8.479 | 5.001 | 4.935 | **+1.32%** |
| LC2-ALB-ENF | 0.134343 | **0.217037** | Ts=18.6 | 35.461 | 35.257 | **+0.58%** |
| LC3-SIPI-DCB | 0.0048579 | 0.0048579（=VCCT 值） | Tn=8.654 | 0.459 | 0.480 | **+4.45%** |

> Gc 标注"能量反演"者：迭代中按 P∝√Gc 实测缩放律自试验峰值反演（初值=VCCT 提取值）；
> 全部 5 工况收敛于 5% 容差。批次与复核口径见快照 `1_Code_Cal_Result/report/快照/`。

### 4.2 标定对比曲线（5 张，已入库 `docs/figures/`）

> 源 `1_Code_Extract_Result/Curve/`（结果目录 git 忽略，故复制入库）；
> 黑虚线为 CZM 标定响应，彩色实线为三试件合成试验数据，标注峰值与相对偏差。

**LC2-AL 组（胶 A）**

![LC2-AL-DCB 标定对比](docs/figures/fig-curve-LC2-AL-DCB.png)

![LC2-AL-ENF 标定对比](docs/figures/fig-curve-LC2-AL-ENF.png)

**LC2-ALB 组（胶 B）**

![LC2-ALB-DCB 标定对比](docs/figures/fig-curve-LC2-ALB-DCB.png)

![LC2-ALB-ENF 标定对比](docs/figures/fig-curve-LC2-ALB-ENF.png)

**LC3-SIPI 组**

![LC3-SIPI-DCB 标定对比](docs/figures/fig-curve-LC3-SIPI-DCB.png)

### 4.3 计算结果文件与过程记录

> 全部来自已落盘数据；matplotlib 自绘脚本见仓库根 `.make_figures.py`（可复跑），
> 截图与图均存 `docs/figures/` 并就地引用。

**① 工况级交付汇总**（数据源：`1_Code_Extract_Result/结果汇总.csv` / `导出清单.csv`）

![交付状态一览（结果汇总/导出清单）](docs/figures/fig-delivery-summary.png)

**② CZM 迭代过程图**（数据源：`1_Code_Cal_Result/CZM/迭代记录/` 文件夹，逐工况 `<工况>_<DCB/ENF>.csv`）

两个代表工况：割线多轮逼近 vs Gc 能量反演一步命中。左图为 P_peak 逐轮收敛轨迹（标注 dev），
右图为强度 T 与 Gc 的演化（双轴），数据逐行来自迭代记录 CSV。

![LC2-ALB-DCB 割线迭代 10 轮收敛](docs/figures/fig-iter-LC2-ALB-DCB.png)

![LC2-ALB-ENF Gc 能量反演 2 轮命中](docs/figures/fig-iter-LC2-ALB-ENF.png)

**③ Gc 能量反演溯源表**（数据源：`V2_summary.csv` 备注 + 各轮 `meta.json` 的 czm.Gc）

| 工况 | VCCT 初值 | CZM 反演终值 | 缩放因子 | 依据 |
|---|---|---|---|---|
| LC2-AL-DCB | 0.794150 | 0.600977 | ×0.757 | P∝√Gc 实测缩放律（低灵敏度改道） |
| LC2-AL-ENF | 0.482718 | 1.117760 | ×2.316 | 同上 |
| LC2-ALB-DCB | 0.338767 | 0.256584 | ×0.757 | 同上 |
| LC2-ALB-ENF | 0.134343 | 0.217037 | ×1.616 | 同上 |
| LC3-SIPI-DCB | 0.0048579 | 0.0048579（=VCCT） | ×1.000 | 首轮即收敛，无需反演 |

**④ VCCT 裂尖 G 加载史**（数据源：`1_Code_Cal_Result/VCCT/<工况>/run/<作业>_extract_g.csv`；脚本 `.make_figures.py`）

![LC2-AL-ENF 裂尖 GII 随加载上升至 Gc](docs/figures/fig-vcct-g-history.png)

> 力控加载 P=|F|·t 下 GII 单调上升，峰值帧 GII=0.4827 N/mm 即提取的 GcII（Gc 单点峰值法）；
> 灰色虚线为手工 VCCT 闭合积分，用于交叉校核；GI 近零印证 II 型主导。

**⑤ 批次记录与快照**（数据源：`1_Code_Cal_Result/report/记录/`、`report/快照/`）

![批次清单与发布状态（工件 sha256 校验）](docs/figures/fig-batch-record.png)

**⑥ CZM 迭代记录文件夹与求解现场**（数据源：`1_Code_Cal_Result/CZM/迭代记录/` + 各收敛轮 `run/*.sta`、`*.msg`）

![CZM 迭代记录/求解日志截图](docs/figures/fig-solver-log.png)

> `迭代记录/` 内每工况一份 CSV（轮次/输入参数/输出峰值/dev/灵敏度/判定），
> 与收敛轮作业目录的 .sta/.msg 一起构成"逐轮可追溯"的计算现场；
> §4.3 ② 的两张过程图即由该文件夹 CSV 自绘。

**关于 LC1**：LC1-CFRP 组（DCB/ENF）已于 2026-11-26 定案退出结果集（建模层未决问题，
详见 `DECISIONS.md`），交付物与结果展示均不含 LC1；文献定义保留于 §2 备查。

## 5. 目录结构

```
├── README.md / DECISIONS.md   作品集入口 / 技术决策汇总
├── 文献案例/                   文献 PDF + 全文提取
├── docs/figures/              作品集图表（模型截图 + 自绘图 + 结果曲线，git 跟踪）
├── .make_figures.py            作品集自绘图脚本（G 加载史/迭代过程/本构示意，可复跑）
├── 0_MAT/                     材料卡（文献参数：MAT_LC1_CFRP / MAT_LC2_A / MAT_LC2_B / MAT_LC3_SIPI）
├── 0_Test/                    试验数据 xlsx（合成曲线，规范命名 <案例>-<DCB/ENF>.xlsx）
├── 1_Code_Cal/                计算链
│   ├── core/                  公共核心包（v2_* 流水线模块 + CZM_V4/ + VCCT/ 生成器）
│   ├── batch/run_batch.py     批量化计算入口（selftest / test / vcct / czm / report / all）
│   └── config/                specimen_config.xlsx：叠层/几何/工况 Excel 配置
├── 1_Code_Extract/            结果交付抽取（Excel 交付件 / 归档汇总）
├── 1_Code_Cal_Result/         计算结果根（git 忽略）
├── 1_Code_Extract_Result/     抽取交付输出（git 忽略）
└── 9_Old/                     历史原件归档（git 忽略，不属作品集内容）
```

## 6. 环境与依赖

- Abaqus（求解与 ODB 提取由 Abaqus Python 执行；求解命令经 `1_Code_Cal/batch/run_batch.py` 的 `RUN_ABAQUS_EXE` 预设或环境变量 `CZM_ABAQUS_EXE` 指定）
- Python 3 + `openpyxl`（试验数据/配置读取）、`matplotlib`（报告图表）

## 7. 快速开始

```powershell
# 模型生成自检（写临时目录，不碰求解器；验证全链路 import/构建/材料卡）
python 1_Code_Cal/batch/run_batch.py selftest
```

主要阶段（`1_Code_Cal/batch/run_batch.py`，无参数 = 预设阶段链）：

| 阶段 | 作用 |
|---|---|
| `test` | 按 `specimen_config` cases 表逐工况解析 `0_Test/*.xlsx` → 目标 P/δ 归档 |
| `vcct` | 力控制 VCCT 提取裂尖能量释放率 → Gc 初值与 LEFM 护栏 |
| `czm` | Gc 能量自洽反演 + 顺序反演 Tn（DCB）→ Ts（ENF），含探针预估/续算/越峰即杀 |
| `report` | 只读重建：阶段报告、汇总 CSV、快照 |
| `all` | test → vcct → czm → report 全链 |

中断后重跑自动续算：VCCT 摘要有效即跳过、CZM 已收敛轮次跳过、探针复用、失败自动重试。

## 8. 作品集图表清单

| # | 事项 | 状态 |
|---|---|---|
| 1 | §3 模型截图：整体图 ×2 + 细节图 ×3（Abaqus CAE） | 已入库 |
| 2 | §3.6 本构示意图 + §4.3 ④ G 加载史 + §4.3 ② 迭代过程图 ×2（`.make_figures.py` 自绘） | 已入库 |
| 3 | §4.2 结果曲线 5 张（`1_Code_Extract_Result/Curve/` → `docs/figures/`） | 已入库 |
| 4 | §4.3 ①⑤⑥ 交付汇总/批次快照/CZM 迭代记录截图 | 已入库 |
| 5 | 发布终扫：`1_Code_Extract` 旧路径中性化 + 新建干净仓库单提交（绝不携带现有历史） | 待做 |

> 所有 `![]()` 引用均指向 `docs/figures/` 实存文件；自绘图可随时 `python .make_figures.py` 重生成。
