# 无执行环境时的降级流程（手工完成，保底用）

> 只有在 `digitize.py` 跑不起来（没有 Python、没有 shell、缺包且装不上）时才走这里。
> 目标不变：仍然交齐 `data.csv` / `figure.svg` / `result.json`，并在 `uncertainties` 里写明是手工读数。

## 1. 读图，抄下坐标信息

分三段记：

1. **坐标框与刻度**：x 轴刻度值（从左到右）、y 轴刻度值（从下到上）、两轴名称、轴类型（linear / log）。
2. **系列**：每个系列的颜色（写 hex，如 `#1f77b4`）、线或棒、名称。
3. **数据点**：每个系列在 x 轴若干位置读 y 值；读点时用刻度做线性内插（log 轴按十进位内插）。

读数要求（做不到就写进 `uncertainties`，不要编）：

- 每个系列至少 8–15 个点；横轴是类别（样本名）时按类别逐项读。
- 负值要带负号；柱状图按基线 0 读高度。
- 图例遮挡处不补点。

## 2. 写 `data.csv`

表头固定一行，之后每行一个点：

```
series,x,y
Alpha,0,2.10
Alpha,1,3.62
Beta,0,12.05
```

- `series` 用 meta 里的系列名（没有就按图例名）。
- `x`、`y` 用数字，不写单位；类别轴写类别序号（0,1,2…）。

## 3. 写 `figure.svg`

把下面的模板复制成 `figure.svg`，替换占位符。要求：

- 文字全部用 `<text>`（可编辑），不转轮廓；
- 曲线用 `<path>`（`d="M x y L x y ..."`），柱子用 `<rect>`，都放在 `<g id="series-N-data">` 里；
- 不要写 `<image>`、不要 base64、不要引用原图。

```svg
<svg xmlns="http://www.w3.org/2000/svg" width="720" height="480" viewBox="0 0 720 480">
  <rect x="0" y="0" width="720" height="480" fill="#ffffff"/>
  <!-- 坐标框：左上角 (90,40)，右下角 (660,400) -->
  <rect x="90" y="40" width="570" height="360" fill="none" stroke="#000000" stroke-width="1"/>
  <!-- x 刻度：示例为 0 与 10，替换成你的刻度与标签 -->
  <line x1="90" y1="400" x2="90" y2="406" stroke="#000000"/>
  <text x="90" y="424" font-size="12" text-anchor="middle">0</text>
  <line x1="660" y1="400" x2="660" y2="406" stroke="#000000"/>
  <text x="660" y="424" font-size="12" text-anchor="middle">10</text>
  <!-- y 刻度：示例为 0 与 18 -->
  <line x1="84" y1="400" x2="90" y2="400" stroke="#000000"/>
  <text x="80" y="404" font-size="12" text-anchor="end">0</text>
  <line x1="84" y1="40" x2="90" y2="40" stroke="#000000"/>
  <text x="80" y="44" font-size="12" text-anchor="end">18</text>
  <!-- 轴名 -->
  <text x="375" y="452" font-size="13" text-anchor="middle">Time (s)</text>
  <text x="30" y="220" font-size="13" text-anchor="middle" transform="rotate(-90 30 220)">Signal (mV)</text>
  <!-- 系列数据：把坐标换算成像素（x: 90 + (v-xmin)/(xmax-xmin)*570；y: 400 - (v-ymin)/(ymax-ymin)*360） -->
  <g id="series-0-data">
    <path d="M 90 358 L 147 292 L 204 226" fill="none" stroke="#1f77b4" stroke-width="1.6"/>
  </g>
  <g id="series-1-data">
    <path d="M 90 132 L 147 178 L 204 224" fill="none" stroke="#d62728" stroke-width="1.6"/>
  </g>
  <!-- 图例（可省略，但系列名要出现在文字里） -->
  <rect x="540" y="48" width="100" height="40" fill="#ffffff" stroke="#bbbbbb"/>
  <rect x="546" y="56" width="14" height="8" fill="#1f77b4"/>
  <text x="566" y="64" font-size="11">Alpha</text>
  <rect x="546" y="72" width="14" height="8" fill="#d62728"/>
  <text x="566" y="80" font-size="11">Beta</text>
</svg>
```

自检（用眼看）：有没有 `<image` 或 `data:image`；`<text>` 里是否出现两轴名称与每个系列名；每个 `series-N-data` 组里是否至少有一个带颜色的 `<path>` 或 `<rect>`。

## 4. 写 `result.json`

```json
{
  "case_id": null,
  "result": {"data_csv": "data.csv", "figure_svg": "figure.svg",
             "series": [{"name": "Alpha", "type": "line", "n_points": 12}],
             "n_rows": 24},
  "evidence": [{"kind": "manual", "detail": "无执行环境，按刻度内插手工读数；x 刻度 0..10，y 刻度 0..18"}],
  "status": "partial",
  "uncertainties": ["手工读数，未做像素级标定；误差约 ±0.5% 满量程"]
}
```

`status` 写 `partial`（手工路径达不到像素级精度时），`uncertainties` 写明「手工读数」与具体限制。
