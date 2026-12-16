---
name: curve-image-digitizer
description: 从只有位图的科研曲线图或竖棒图中恢复数据并重绘为可编辑 SVG。适用于「只留下 PNG/JPG 图、需要恢复坐标与系列数据、再产出可编辑矢量图」的场景；不处理照片、示意图、复杂工程图或非二维曲线/竖棒图。
---

# 曲线图片的数据恢复与可编辑重绘

## 1. 什么时候用

- 输入是一张二维线图（折线/平滑曲线）或竖棒图（含分组、正负柱）的 PNG/JPG，另有一个 `meta.json` 给出坐标刻度、轴类型、轴名称、系列名称/颜色/图表类型。
- 产出三样：`data.csv`（`series,x,y`）、`figure.svg`（文字可编辑、数据为真实矢量对象）、`result.json`。

**不处理**：极坐标、3D、双 y 轴共像素区、对数 x 轴、只靠线型区分而无颜色差异的系列、没有坐标框也没有像素刻度的图、照片/示意图/复杂工程图。遇到时在 `result.json` 的 `uncertainties` 写明，不要硬编。

## 2. 运行时怎么做（照这个顺序）

1. **找输入**：在平台给的输入目录里找 `*.png`/`*.jpg` 与 `meta.json`（通常就在任务提示给出的 `/input` 或当前工作目录）。
2. **跑脚本**（脚本在 Skill 目录内，路径用实际位置：平台挂载的 Skill 目录如 `/skills/weekly-skill/`，或提交目录）：

   **推荐一条命令**（自动找图与 meta、默认写到 `/app/output`）：

   ```
   python /skills/weekly-skill/run.py
   ```

   固定接口（题面约定的调用方式，三个位置参数，不要改顺序）：

   ```
   python digitize.py <图片> <meta.json> <输出目录>
   ```

   例：`python /skills/weekly-skill/digitize.py /input/figure.png /input/meta.json /app/output`

   没有任何第三方包也能跑：`digitize.py` 发现缺 `numpy` 时会自动转交同目录的 `digitize_lite.py`（纯标准库实现：自带 PNG 解码、标定、取点、手写 SVG，CLI 与输出完全相同，只支持 PNG）。也可以直接 `python digitize_lite.py <图片> <meta.json> <输出目录>`。
3. **看 `result.json`**：`status` 为 `success` 才直接交付；`partial` 先读 `uncertainties` 按第 5 节补救再重跑一次。
4. **确认产物真实存在**：`data.csv` 首行必须是 `series,x,y`，有数据行；`figure.svg` 存在且能被解析（自检里 `self_check.ok=true`）。缺文件或为空 → 重跑并查错。
5. 在最终回复里说明：输出文件路径、`status`、任何 `uncertainties`。

**缺依赖时**：脚本需要 `numpy`（必需）、`Pillow` 或 `matplotlib`（读图至少其一）、`matplotlib`（可选，只影响矢量重绘质量）。缺包先 `pip install numpy matplotlib pillow`（无网络则跳过：matplotlib 缺失时脚本会自动改用内置的手写 SVG 生成器，Pillow 缺失时自动改用 matplotlib 或内置 PNG 解码，功能仍可用）。

**没有执行环境时**（shell/Python 不可用，或上面两步都跑不起来）：改走 `references/manual-fallback.md` 的手工流程——按刻度内插读点、按模板手写 SVG（只用 `<text>`/`<path>`/`<rect>`）、`status` 写 `partial` 并在 `uncertainties` 写明「手工读数」。无论走哪条路，三个产物必须真实生成并在最终回复给出路径。

## 3. 输入

- `meta.json` 键名会因来源而变。脚本内置归一化解析，兼容：
  - 轴：`x_axis`/`x`/`xaxis`/`axes.x`；刻度 `ticks`/`tick_values`/`major_ticks`；标签 `name`/`label`/`title`；类型 `scale`/`axis_type`/`type`（`linear`、`log`、`proportional`）；范围 `limits`/`range`/`min`+`max`；像素刻度 `tick_px`/`tick_positions`。
  - 系列：`series` 为列表或 `{名称: {...}}` 字典；颜色 `color`/`colour`/`hex`/`fill`/`stroke`；类型 `type`/`kind`/`chart_type`。
- 刻度写法 `10^3`、`1e3`、`10³` 都能解析；`[0,1,2,3]` 配 `scale=log` 时脚本会自动尝试「刻度即指数」的解释。
- 依赖：`numpy`、`matplotlib`、`Pillow`；`scipy` 可选（缺了也能跑，只是连通域用纯 Python）。缺包时先 `pip install numpy matplotlib pillow`。

## 4. 输出（写入 `<输出目录>`）

| 文件 | 内容 |
|---|---|
| `data.csv` | 表头严格为 `series,x,y`；每行一个采样点；按系列顺序、x 升序 |
| `figure.svg` | 可编辑矢量重绘：文字是 `<text>`（`svg.fonttype='none'`），每系列数据对象带 `gid="series-i-data"` |
| `result.json` | 平台统一字段（见下） |

`result.json` 结构：

```json
{
  "case_id": "<取自 meta，没有则 null>",
  "result": {
    "data_csv": "data.csv",
    "figure_svg": "figure.svg",
    "series": [{"name": "Alpha", "type": "line", "n_points": 26}],
    "xlim": [0, 10], "ylim": [0, 18], "n_rows": 68,
    "calibration": {"x": {...}, "y": {...}},
    "self_check": {"ok": true, "n_image": 0, "n_text": 17, "all_names_in_text": true},
    "diagnostics": {"frame_px": [...], "tick_px_x": [...], "tick_px_y": [...], "warnings": []}
  },
  "evidence": [{"kind": "calibration", "axis": "y", "detail": {...}}, ...],
  "status": "success | partial | failed",
  "uncertainties": ["..."]
}
```

`evidence` 逐条记录：坐标框像素、两轴标定来源（刻度内点数、残差、是否退化为框边兜底）、每系列点数与颜色、自检结果。`status`：`success`＝三件产物齐全且自检通过；`partial`＝有产物但某步退化（看 `uncertainties`）；`failed`＝读不到图/无法定位坐标框。

## 5. 判读 result.json 与补救

- `status == "success"`：直接交付。
- `status == "partial"`：读 `uncertainties` 逐条判断，常见三种：
  1. 刻度未命中（`x/y calibration used frame edges ...`）→ 若 meta 有 `limits` 或 `tick_px`，核对后重跑；没有就接受兜底并在回复里写明标定来源。
  2. 某系列 `no pixels matched` → 颜色写错或被遮挡；把 meta 里该系列颜色改成图中实际颜色（如 `#1f77b4`）后重跑。
  3. `frame not detected` → 图只有 L 形轴；脚本已用非背景包围盒兜底，交付时写明置信度较低。
- `status == "failed"`：查 `uncertainties`（读图失败/无坐标框），修输入或说明原因；不要伪造产物。

## 6. 算法要点（脚本已实现，排错时对照）

1. 读图与去 alpha：PIL 旋转校正，RGBA 先按边框估背景再合成。
2. 坐标框：深色中性像素里找长横/长竖线，用**线中心**而不是最长连续段（角上的刻度线会把 longest run 拉长 5 px）。
3. 刻度：找与轴脊相连的短垂直段，按**刻度线长度**筛主刻度（对数轴的 2×10ⁿ 次刻度间距恰为 log10(2)≈0.301 个十进位、几何上等距，只看「等间隔」会认错）。
4. 标定：两点 RANSAC 枚举像素↔刻度值配对，线性或 log 变换空间打分，内点最小二乘精修；`limits` 给定时用它破同分（等距刻度集合存在整体平移一个十进位的歧义）。
5. 系列分离：像素到「背景→目标色」线段的距离 + hue 方向余弦（挡掉 0.8 灰的图例框与文字）。
6. 取点：按列扫描，列内 run 分割并按与上一列连续性选段；RDP（相对容差 0.2%）抽稀。竖棒用连通域取上/下边与列宽，按基线判正负，每根柱一行。
7. 重绘：只用 meta 当 ground truth：固定 `xlim/ylim`、固定刻度与标签、`useOffset=False`、关次刻度、不用 mathtext、不栅格化、`svg.hashsalt` 固定；axes position 与原图像素框比例一致。
8. 自检：解析 SVG XML，确认无 `<image>`/base64、`<text>` 含轴名与系列名、每系列都有带颜色的 `<path>`。

## 7. 边界与诚实性

- 恢复的是「图上可辨认」的数值，不等于找回原始测量记录；不要声称恢复了未被绘制的数据。
- 被图例/标注遮挡的区段没有数据点：不要插值补造；在说明里指出遮挡位置。
- 不要把原图位图塞进 SVG；不要把 PNG/JPG/DOCX/PDF 放进 Skill 包。
