---
name: curve-image-digitizer
description: 从只有位图的科研曲线图或竖棒图中恢复数据并重绘为可编辑 SVG。适用于「只留下 PNG/JPG 图、需要恢复坐标与系列数据、再产出可编辑矢量图」的场景；不处理照片、示意图、复杂工程图或非二维曲线/竖棒图。
---

# 曲线图片的数据恢复与可编辑重绘

## 什么时候用

- 输入是一张二维线图（折线/平滑曲线）或竖棒图（含分组、正负柱）的 PNG/JPG，另有一个 `meta.json` 给出坐标刻度、轴类型、轴名称、系列名称/颜色/图表类型。
- 目标是得到三样东西：`data.csv`（`series,x,y`）、`figure.svg`（文字可编辑、数据为真实矢量对象）、`result.json`。

## 不处理的情况（直接说明限制，不要硬编）

- 坐标轴不是二维直角坐标（极坐标、3D、双 y 轴叠加同一像素区）。
- 对数 x 轴（题面约定 x 为线性；遇到时在 `result.json` 的 `uncertainties` 里写明）。
- 系列只靠线型/标记区分而没有颜色、或两个系列颜色在图片里几乎相同（如都是灰）。
- 图片里没有坐标框/刻度可供标定，且 meta 也没有给出像素刻度或数值范围。

## 输入

- `meta.json` 的键名会因来源而变。脚本内置归一化解析，兼容：
  - 轴：`x_axis`/`x`/`xaxis`/`axes.x`；刻度 `ticks`/`tick_values`/`major_ticks`；标签 `name`/`label`/`title`；类型 `scale`/`axis_type`/`type`（`linear`、`log`、`proportional`）；范围 `limits`/`range`/`min`+`max`；若给出像素刻度 `tick_px`/`tick_positions` 会直接使用。
  - 系列：`series` 为列表或 `{名称: {...}}` 字典；颜色 `color`/`colour`/`hex`/`fill`/`stroke`；类型 `type`/`kind`/`chart_type`。
- 建议调用前先看一眼 meta 里刻度值的写法：`10^3`、`1e3`、`10³` 都能解析；`[0,1,2,3]` 配 `scale=log` 时脚本会自动尝试「刻度即指数」的解释。

## 调用（固定 3 个位置参数）

```
python digitize.py <图片> <meta.json> <输出目录>
```

- 依赖：`numpy`、`matplotlib`、`Pillow`；`scipy` 可选（缺失时脚本用纯 Python 连通域，功能不变、速度慢一些）。
- 脚本自包含在包根目录 `digitize.py`，不依赖网络。
- 运行时间约 2–5 秒/张（1000 px 量级）。

## 输出

输出目录下固定三个文件：

| 文件 | 内容 |
|---|---|
| `data.csv` | 表头严格为 `series,x,y`；每行一个采样点；按系列顺序、x 升序 |
| `figure.svg` | 可编辑矢量重绘：文字是 `<text>`（`svg.fonttype='none'`），每系列数据对象带 `gid="series-i-data..."` |
| `result.json` | `status`（success/partial/failed）、`result`（行数、轴范围、系列点数）、`calibration`（拟合参数与内点数）、`self_check`、`uncertainties` |

## 算法要点（脚本已实现，供排错时对照）

1. **读图与去 alpha**：PIL 旋转校正，RGBA 先按边框估计背景色再合成。
2. **定位坐标框**：深色中性像素（灰度低、色度低）里找长横/长竖线，用线中心得到 `x0,x1,y0,y1`；找不到时退化为非背景像素包围盒并记入 `uncertainties`。
3. **刻度检测**：在框外/框内窄带里找与轴脊相连的短垂直段，按「长度」筛掉次刻度（对数轴的 2×10ⁿ 次刻度与 10ⁿ 主刻度间距不同但可能巧合等距，必须靠长度区分）；优先用主刻度。
4. **标定**：把刻度像素与 meta 刻度值配对，用两点 RANSAC 在建变换空间（线性或 log）里枚举假设，按内点数/残差打分，再用内点最小二乘精修。若 meta 给了 `limits`，同分假设按「框边反算出的值是否与 limits 一致」选优。刻度没检出时退化为「框边 ↔ limits/刻度范围」，并在 `uncertainties` 写明。
5. **系列分离**：像素到「背景→目标色」线段的距离（含 hue 方向余弦，挡掉灰色图例框/文字），并按颜色在框内做连通域清理（去掉图例短线、噪点）。
6. **取点**：折线按列扫描，列内分段后按与上一列的连续性选段（避免多条线交叉时串线）；用 RDP（相对容差 0.2%）抽稀。竖棒按连通域拿到上/下边与列宽，正柱取顶、负柱取底，基线为 0（轴内）或框底。每根柱一行。
7. **重绘**：只用 meta 当 ground truth：固定 `xlim/ylim`（meta limits 或框边反算值）、固定刻度与标签、`useOffset=False`、关掉次刻度、不用 mathtext（避免文字被拆成逐字符 tspan）、不栅格化、`svg.hashsalt` 固定掉时间戳；轴框用的 axes position 与原图像素框比例一致。
8. **自检**：解析 SVG XML，确认无 `<image>`/base64、`<text>` 数量足够且包含所有轴名/系列名、每个系列都有带颜色的 `<path>` 数据组。

## 判读 result.json（AI 必须做的一步）

- `status == "success"`：直接交付三个文件。
- `status == "partial"`：读 `uncertainties` 逐条判断，常见三种：
  1. `tick detection` 未命中 → 检查 meta 是否给了 `tick_px` 或 `limits`；补上后再跑一次。
  2. 某系列 `no pixels matched` → 颜色写错或该系列被深色遮挡；把 meta 颜色改成图中实际颜色（如 `#1f77b4`）重跑。
  3. `frame not detected` → 图片没有完整框线（只有 L 形轴）；脚本会用非背景包围盒兜底，需要在交付说明里写明标定置信度较低。
- 有任何 `uncertainties` 时，在交付说明里如实写明（例如「y 轴用框边+limits 标定，未检出刻度」），不要隐去。

## 边界与诚实性

- 恢复的是「图上可辨认」的数值，不等于找回原始测量记录；不要声称恢复了未被绘制的数据。
- 被图例/标注遮挡的区段没有数据点：不要插值补造；在说明里指出遮挡位置。
- 不要把原图位图塞进 SVG；不要把 PNG/JPG/DOCX/PDF 放进 Skill 包。
