# 香港六合彩本地看板 · 设计规范系统 v1.0

> **UI Designer（像素君）** · 设计系统 / 组件库 / 可访问性 / 像素级界面规范
> 设计系统日期：2026-12-20 · 状态：Ready for developer handoff
> 适用范围：`index.html`（预测看板）、`review.html`（复盘总览）、`history.html`（历史开奖）、`assessment.html`（评估报告）

---

## 0. 概述

### 0.1 规范化对象

产品现有视觉来自两处相互独立的样式源：

| 来源 | 性质 | 问题 |
|---|---|---|
| `web_app.py` → `_BASE_CSS` | 浅色看板样式，约 210 行 | 变量均为扁平 `--xxx`，无语义分层；部分色值对比度不足 |
| `assessment.html` → 内嵌 `<style>` | 深色 Hero + 报告页样式 | 另起一套 `--ink / --r / --red` 变量，与看板不同名不同值 |

**规范化结果**：统一为三层令牌体系、19 个组件族、一套可验证的 WCAG AA 标准，并保留兼容别名实现零破坏渐进迁移。

### 0.2 交付物

| 文件 | 内容 |
|---|---|
| `design_tokens.css` | 令牌唯一真源（442 个自定义属性定义，`:root` 内 409），含三层结构、兼容别名、深色主题预备、reduced-motion 与第三批 FX 令牌 |
| `05_design_system.html` | 活规范站：色板（可复制）、对比度审计、字阶、间距尺、组件库真实渲染、状态矩阵、Do/Don't、检查清单 |
| `DESIGN_SYSTEM.md` | 本文档：完整规格、标准、迁移步骤与 QA 流程 |

### 0.3 设计原则（优先级排序，冲突时以上位为准）

| 编号 | 原则 | 说明 |
|---|---|---|
| P1 | **可访问性优先** | 文字 ≥ 4.5:1，UI 图形 ≥ 3:1；色彩非唯一信息载体；键盘可达；动效可关闭 |
| P2 | **系统化而非特例** | 组件只引用 Component 层令牌；禁止写死色值/尺寸/时长；主题切换只覆盖 Semantic 层 |
| P3 | **一致性胜过新奇** | 同类信息用同类组件，同一状态全站表现相同 |
| P4 | **性能与克制** | 零外部依赖、纯 CSS 动效；动画仅渐进增强，1.2s 兜底保证内容可见 |

---

## 1. 设计令牌体系

### 1.1 三层架构

```
Layer 1  Primitive   原子色板（--blue-600 / --ink-500 …）  仅作取值来源
   ↓
Layer 2  Semantic    语义角色（--color-brand / --color-text-muted …）  主题切换只改这层
   ↓
Layer 3  Component   组件别名（--card-bg / --ball-bg / --nav-link-active-bg …）  组件 CSS 只引用这层
   ↓
Compat   Aliases     旧变量名（--accent / --muted / --shadow …）指向新语义层
```

**硬约束**：组件 CSS 禁止跨层直接引用 Primitive；`Semantic` 层是唯一的主题切换点。这是深色主题只需 27 行覆盖即可生效的原因。

### 1.2 命名约定

| 模式 | 含义 | 示例 |
|---|---|---|
| `--{hue}-{n}` | Primitive 色阶，n 越大越深 | `--blue-600`、`--teal-700` |
| `--color-{role}` | Semantic 角色 | `--color-text-muted` |
| `--color-{semantic}-fill` | 填充/图形色，要求 ≥ 3:1 | `--color-warning-fill` |
| `--color-{semantic}-text` | 文字色，要求 ≥ 4.5:1 | `--color-warning-text` |
| `--color-{semantic}-soft` | 浅背景 | `--color-success-soft` |
| `--{component}-{part}` | 组件令牌 | `--table-head-bg` |
| `--space-{n}` / `--text-{step}` / `--dur-{step}` | 尺度令牌 | `--space-4`、`--text-md` |

### 1.3 令牌清单

| 类别 | 数量 | 取值 / 范围 |
|---|---|---|
| Primitive 色板 | 117 | 原 37 + 第三批 80（扩展色阶 32 + `--alpha-*` 半透明 47 + black）；新增值均来自既有页面字面量 |
| Semantic 角色 | 38 | surface 6 / text 5 / brand 3 / status 9 / domain 6 / 其余；第三批起只引用 Primitive |
| Component 令牌 | 189+ | 原 60+ + 第三批 129（`--fx-*` 98 个单值别名 + 31 个组合渐变/阴影/晕光令牌）；只引用下层 |
| 排版 | 27 | font-stack 2、字阶 10、字重 5、行高 4、字距 4 |
| 间距 | 10 | 4 / 8 / 12 / 16 / 18 / 24 / 32 / 40 / 48 / 64 px |
| 圆角 | 5 | 10 / 12 / 16 / 20 / 999px |
| 阴影层级 | 5 | elevation-0/1/2/3 + elevation-brand |
| 动效 | 9 | 5 档时长 + 3 种缓动 + stagger-step |
| Z-index | 6 | 0 / 5 / 10 / 100 / 200 / 300 |
| 布局 | 6 | 容器 2 + 断点 4 |
| 兼容别名 | 28 | `--bg` / `--accent` / `--muted` / `--radius` / `--shadow` … |
| 深色主题覆盖 | 27 | 仅 Semantic 层 |

**合计 442 个自定义属性定义**（含深色主题覆盖与 reduced-motion 重定义）；第三批净增 209 个：80 个 Primitive + 129 个 Component。所有新增值都是等价搬运，未引入新颜色。

### 1.4 兼容别名（零破坏迁移的关键）

```css
--bg: var(--color-bg);          --surface: var(--color-surface);
--text: var(--color-text);      --muted: var(--color-text-muted);
--accent: var(--color-brand);   --accent-soft: var(--color-brand-soft);
--teal: var(--color-success-fill);  --amber: var(--color-warning-fill);
--red: var(--color-danger-fill);    --radius: var(--radius-lg);
--shadow-sm: var(--elevation-1);    --shadow: var(--elevation-2);
--ease: var(--ease-standard);       --grad: var(--brand-mark-bg);
```

引入 `design_tokens.css` 后，现有 `_BASE_CSS` 无需任何改动即可运行；别名把旧变量名映射到新的（且已修正对比度的）语义值。

> ⚠️ 注意：`--radius-sm` 在新体系中同名同值（10px），**不要再定义指向自身的别名**，否则会造成 CSS 自定义属性循环引用而失效。

---

## 2. 色彩系统与 WCAG 审计

### 2.1 品牌与语义色

| 角色 | 令牌 | 色值 | 用途 |
|---|---|---|---|
| 品牌主色 | `--color-brand` | `#3b5bdb` | 主按钮、当前导航、链接、焦点环 |
| 品牌悬停 | `--color-brand-hover` | `#4263eb` | 按钮 hover |
| 品牌浅底 | `--color-brand-soft` | `#e9efff` | 徽章、hover 行、hover 控件 |
| 成功填充 | `--color-success-fill` | `#0ca678` | 进度条、状态点、KPI 色条 |
| 成功文字 | `--color-success-text` | `#087f5b` | KPI 数值、teal 徽章 |
| 警示填充 | `--color-warning-fill` | `#f08c00` | 球号、进度条、KPI 色条 |
| 警示文字 | `--color-warning-text` | `#a35a00` | KPI 数值、amber 徽章 |
| 危险填充 | `--color-danger-fill` | `#e03131` | 特别号球、KPI 色条 |
| 危险文字 | `--color-danger-text` | `#c92a2a` | 危险文字、报告红字 |
| 主文本 | `--color-text` | `#16223c` | 标题、正文 |
| 次文本 | `--color-text-2` | `#48587a` | 表头、导航、标签 |
| 弱化文本 | `--color-text-muted` | `#5f6f8f` | 提示、元信息、页脚 |

**角色纪律（v1.0 核心新增）**：每个语义色拆为 `*-fill`（图形，≥3:1）与 `*-text`（文字，≥4.5:1）。填充色只用于球体、进度条、色条、状态点；任何文字必须改用 `*-text`。

### 2.2 对比度实测（WCAG 2.1 相对亮度公式）

对现有页面 **23 组**真实文字/背景组合实测：**14 组达 AA 正文，7 组仅 AA Large/UI，2 组不达标**。

| 组合 | 现状 | 判定 | v1.0 修复 | 修复后 |
|---|---|---|---|---|
| muted / surface | `#7b89a5` 3.52:1 | Large only | `#5f6f8f` | **5.05:1** |
| muted / surface2 | 3.31:1 | Large only | `#5f6f8f` | **4.75:1** |
| teal / surface（文字） | `#0ca678` 3.12:1 | Large only | `#087f5b` | **5.00:1** |
| badge-teal | `#0ca678` / `#e3f9f1` 2.83:1 | **不达标** | `#087f5b` | **4.55:1** |
| amber / surface（文字） | `#f08c00` 2.48:1 | **不达标** | `#a35a00` | **5.22:1** |
| badge-amber | `#b26600` / `#fff4e0` 4.02:1 | Large only | `#a35a00` | **4.79:1** |
| assessment red / card | `#e5484d` 3.91:1 | Large only | `#c92a2a` | **5.46:1** |
| white / ball gradient | 3.76:1 | Large only | 粗体数字 + 内阴影，受控例外 | 标注保留 |
| text / surface | `#16223c` 15.81:1 | AA 正文 | — | 保持 |
| text2 / surface | 7.11:1 | AA 正文 | — | 保持 |
| brand / surface | 5.67:1 | AA 正文 | — | 保持 |
| white / brand | 5.67:1 | AA 正文 | — | 保持 |
| accent / accent-soft | 4.93:1 | AA 正文 | — | 保持 |
| hit 文字 / 球 | `#3d2600` 9.28:1 | AA 正文 | — | 保持 |
| pool-hit 文字 / 底 | `#8a5200` 5.70:1 | AA 正文 | — | 保持 |
| assessment sub / ink | 10.93:1 | AA 正文 | — | 保持 |

**落地状态**：上表前 6 项（muted / surface、muted / surface2、teal 文字、badge-teal、amber 文字、badge-amber）在首批由 `web_app.py` 看板样式修复；第二批把 `assessment red / card`（原 `#e5484d` 3.91:1）连同报告页的 tag 红/琥珀/绿、10–11px 阈值标注、KPI 警示值一并切到 `*-text` 合规档，并让报告页共享同一令牌层。`white / ball gradient` 为受控例外。两批复测后全站无「不达标」与「Large-only 用于小文字」组合。第三批只做「页面字面量 → Component 令牌 → Primitive 原子」的等价搬运，色值集合不变，上述合规结论全部沿用。

**结论**：v1.0 后所有正文文字组合 ≥ 4.5:1；装饰填充保留 ≥ 3:1 图形角色。唯一受控例外是球体白字（14px/800 粗体 + 内阴影 + 深色渐变），实测可读；若未来放大球体或改浅底色必须重新审计。

### 2.3 合规色阶（新增）

| 令牌 | 色值 | on white | on 对应 soft 底 |
|---|---|---|---|
| `--ink-500` | `#5f6f8f` | 5.05:1 | 4.75:1 (surface2) |
| `--teal-600` | `#0a805d` | 4.93:1 | 4.48:1 |
| `--teal-700` | `#087f5b` | 5.00:1 | 4.55:1 |
| `--amber-600` | `#b26600` | 4.38:1 | 4.02:1 |
| `--amber-700` | `#a35a00` | 5.22:1 | 4.79:1 |
| `--red-600` | `#c92a2a` | 5.46:1 | — |

### 2.4 深色主题（预备）

`[data-theme="dark"]` 仅覆盖 Semantic 层：背景切到 `#0b1220 / #152344`，文本切到 `#eef2fb / #9aabc9`，品牌切到 `#7c96ff`，状态色改为高亮档，并覆盖 header/kpi 渐变与阴影。Component 层与兼容别名自动继承，无需逐项改写。

---

## 3. 排版系统

**字体栈**
```
--font-sans:    -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif
--font-numeric: ui-monospace, "SFMono-Regular", "JetBrains Mono", Menlo, Consolas, monospace
```

**字阶**（行高随字号递减；数字统一 `font-variant-numeric: tabular-nums`）

| 令牌 | 字号 | 用途 |
|---|---|---|
| `--text-2xs` | 11px | 页脚、徽章、序号 |
| `--text-xs` | 12px | 标签、提示、表头 |
| `--text-sm` | 13px | 表体、元信息 |
| `--text-base` | 14px | 导航、控件 |
| `--text-md` | 15px | 卡片标题 |
| `--text-lg` | 17px | 分区标题 |
| `--text-xl` | 20px | 小标题 |
| `--text-2xl` | 24px | 章节标题 |
| `--text-3xl` | 30px | 大标题 |
| `--text-4xl` | 36px | 展示标题 |

**字重**：400 / 500 / 600 / 700 / 800（分别对应正文、medium、导航与标签、标题与表头、KPI 与球号）
**行高**：1.2（tight）/ 1.4（snug）/ 1.55（normal，body 默认）/ 1.7（relaxed）
**字距**：-0.5px（KPI）/ -0.2px（标题）/ 0 / 0.3px（label）

---

## 4. 间距、布局与响应式

### 4.1 间距尺

**4px 基准单位**，8px 以上遵循 8pt 节奏。所有 padding / gap / margin 必须取自令牌。

`--space-1:4px` · `--space-2:8px` · `--space-3:12px` · `--space-4:16px` · `--space-5:18px`（兼容历史 card padding）· `--space-6:24px` · `--space-8:32px` · `--space-10:40px` · `--space-12:48px` · `--space-16:64px`

### 4.2 容器与栅格

| 项 | 值 |
|---|---|
| 看板容器 | `max-width:1180px`，padding `24px 18px 48px` |
| 报告容器 | `max-width:1080px`，`margin:-58px auto 0` 与 Hero 重叠 |
| KPI 栅格 | `repeat(auto-fit, minmax(180px, 1fr))`，gap 14px |
| 卡片栅格 | `repeat(auto-fill, minmax(280px, 1fr))`，gap 14px |
| 卡片内边距 | `16px 18px` |
| 网格间距 | 14px；KPI 间距 14px |

### 4.3 断点策略

| 断点 | 布局行为 |
|---|---|
| base ≥ 1025px | 双栏（规范站）、KPI 4 列、球号 36px、导航 pill |
| ≤ 1024px | 规范站目录转横向标签、主区单栏 |
| ≤ 820px | KPI 2 列、导航换行铺满、卡片内边距收紧、报告 Hero 单栏 |
| ≤ 768px | 导航纵向铺满等分、栅格单列、球号 30px、表格横向滚动 |
| ≤ 520px | KPI 2 列、grid5 单列、隐藏副标题、色板 2 列 |

**降级顺序**：容器宽度与内边距递减 → 栅格列数递减 → 组件尺寸递减。表格始终 `overflow-x:auto`，不压缩数字（避免号码换行误读）。

---

## 5. 圆角、阴影与层级

| 圆角 | 值 | 用途 |
|---|---|---|
| `--radius-sm` | 10px | 表格、控件、导航降级态 |
| `--radius-md` | 12px | 规范卡、演示区 |
| `--radius-lg` | 16px | 主卡片、KPI、Header |
| `--radius-xl` | 20px | 大容器 |
| `--radius-pill` | 999px | 导航、徽章、进度条、色条 |

| 阴影 | 用途 |
|---|---|
| `--elevation-0` | 平面 / 内嵌区块 |
| `--elevation-1` | 卡片默认、KPI |
| `--elevation-2` | Header、卡片 hover、目录 |
| `--elevation-3` | 浮层、Toast、报告卡 hover |
| `--elevation-brand` | 品牌标识（含内高光） |

**Z-index**：`--z-base:0` / `--z-raised:5` / `--z-nav:10` / `--z-overlay:100` / `--z-progress:200` / `--z-toast:300`

---

## 6. 动效规范

动效为**渐进增强**：JS 添加 `html.motion-ready` 后才启用；静态导出、打印、内嵌预览与减少动画偏好下自动降级为完整静态内容。

| 令牌 | 时长 | 适用 | 缓动 |
|---|---|---|---|
| `--dur-instant` | 120ms | 阅读进度条、数值反馈 | linear |
| `--dur-fast` | 180ms | hover、按钮、行高亮 | ease |
| `--dur-normal` | 300ms | 状态切换、宽度变化 | ease |
| `--dur-slow` | 660ms | 滚动渐入（IntersectionObserver） | `--ease-standard` |
| `--dur-ambient` | 5s | 光泽扫过、呼吸、浮动、雷达旋转 | linear / ease-in-out |

**缓动**：`--ease-standard: cubic-bezier(.22,.61,.36,1)` · `--ease-decelerate: cubic-bezier(.2,.7,.2,1)` · `--ease-spring: cubic-bezier(.34,1.56,.64,1)` · `--stagger-step: 50ms`

**关键帧**：`ms-rise-in`（入场）、`ms-pop-in`（球号弹入）、`ms-bar-grow`（进度条生长）、`ms-shine`（光泽）、`ms-breathe`（光晕呼吸）、`ms-mark-float`（标识浮动）；规范站另有 `ds-drift` / `ds-spin`。

**两条硬要求**
1. **1.2s 兜底定时器**：把未进入视口的 `.ms-reveal` / `.ds-reveal` 元素强制加 `in-view`，防止静态快照中 `opacity:0` 内容永久隐藏。
2. **`prefers-reduced-motion` 全量降级**：所有 animation / transition 归零，并把 5 档时长令牌重定义为 0ms。

---

## 7. 组件库（19 个组件族 / 42+ 变体）

| ID | 组件族 | 关键规格 | 主要令牌 |
|---|---|---|---|
| C01 | App Header / Brand | 88px 内容高、品牌标识 52×52 r15、顶边 3px 渐变 | `--header-bg` `--brand-gradient` `--brand-mark-bg` |
| C02 | Nav Pill | 内边距 8px 18px、14px/600、当前页实心 | `--nav-*` |
| C03 | KPI 指标卡 | `minmax(180px,1fr)`、数值 20–28px/800、3px 色条、4 tone | `--kpi-*` `--color-*-text` |
| C04 | Card / Card-head / Section-head | 16px 圆角、16px 18px 内边距、标题 15px/700 | `--card-*` |
| C05 | Badge | 11px/700、3px 10px、pill、3 语义变体 | `--badge-*` |
| C06 | Ball | 36px（sm 28px）、14px/800、4 状态 + 光泽 | `--ball-*` |
| C07 | Pool-num / Rate-bar | 28×28 r8；进度条 6px pill、3 档色 | `--color-hit-bg` `--rate-*` |
| C08 | Table | 表头 12px、表体 13px、斑马纹、hover、横滚 | `--table-*` |
| C09 | Picker / Button / Page-btn | 9px 圆角、14px、主按钮实心、分页 34×34 | `--control-*` |
| C10 | Empty-state / Footer / Skip-link / Progress / Focus | 11–13px；焦点环 2px offset 2px；进度条 3px | `--focus-ring-*` `--z-*` |
| C11 | 诊断卡片（产品特有） | card-head + 说明 + 结论表格，判定须文字+徽章 | `--card-*` `--table-*` |
| C12–C19 | Grid / Grid5 / Stack、Brand-mark、Brand-text、Radar/Hero、Site-nav、TOC、Toast | 布局与规范站辅助族 | `--space-*` `--elevation-*` `--z-*` |

### 状态矩阵

| 组件 | default | hover | focus | active | disabled | empty | loading |
|---|---|---|---|---|---|---|---|
| 导航 / 按钮 | ✓ | ✓ | ✓ | ✓ | — | — | — |
| 卡片 / KPI | ✓ | ✓ | — | — | — | ✓ | — |
| 球号 / 徽章 | ✓ | ✓ | — | ✓ 命中态 | — | — | — |
| 表格 / 分页 | ✓ | ✓ | ✓ | ✓ 当前页 | — | ✓ | — |
| 选择器 / 进度条 | ✓ | ✓ | ✓ | ✓ 生长 | — | — | ✓ 光泽 |

**v1.1 待补缺口**：按钮 disabled（`opacity:.6; cursor:not-allowed; pointer-events:none`）、骨架屏 loading、错误态文案。当前为只读看板，无表单提交与异步写入，缺口不影响现有功能，但新增交互前必须补齐。

### 用法准则

**DO**：组件只引用 Component 令牌 · 彩色文字用 `*-text` · 间距取自 4px 尺 · 数字加 tabular-nums · 结论同时用文字与徽章 · 新动效配 reduced-motion 与兜底 · 表格超宽横滚。

**DON'T**：写死 `#3b5bdb`/`16px` 字面量 · 用 `--amber-400` 做文字色 · 颜色作唯一信息载体 · 新增 13px/15px 离群间距 · 为单页复制一套 token · 让 `opacity:0` 元素无兜底 · 为视觉牺牲键盘焦点可见性。

---

## 8. 可访问性标准（WCAG 2.1 AA）

| 项 | 标准 | 实现 |
|---|---|---|
| 1.4.3 对比度 | 正文 ≥ 4.5:1，大字/UI ≥ 3:1 | 23 组实测 + 合规色阶；球体白字为受控例外 |
| 2.1.1 键盘 | 全功能无鼠标可达 | skip-link、原生控件、Tab 顺序符合视觉顺序 |
| 2.4.7 焦点可见 | 清晰焦点指示 | `:focus-visible` 2px 主色 + offset 2px |
| 1.3.1 信息与关系 | 语义化结构 | header/nav/main/footer，nav 带 `aria-label` |
| 1.4.1 色彩使用 | 颜色非唯一载体 | 状态 = 文字 + 徽章/形状 |
| 2.3.3 动画交互 | 尊重减少动画 | `prefers-reduced-motion` 全量降级 |
| 2.5.5 触控目标 | ≥ 44px（本产品 ≥ 34px，移动端 44px） | page-btn 34×34、导航 8px padding + 14px 字 |
| 1.4.4 文字缩放 | 200% 不破版 | 相对单位与 auto-fit 栅格 |
| 3.1.1 / 主题 | 语言与主题声明 | `lang="zh-HK"`、`theme-color`、`color-scheme` |
| 1.3.1 表格语义 | thead/tbody/th | 完整表格结构 + 横滚容器 |

---

## 9. 开发者交付与迁移步骤

1. **引入令牌层** ✅ 已完成：`design_tokens.css` 置于项目根目录，由 `web_app.py` 的 `_load_design_tokens()` 读取，以 `<style>{_BASE_CSS}\n{_DESIGN_TOKENS_CSS}</style>` **后加载覆盖**方式内联。令牌层的 24 个兼容别名覆盖 `_BASE_CSS` 内联 `:root` 同名变量；文件缺失时返回空串，旧 `:root` 自动兜底，单文件拷贝或异常部署下页面仍完整可用。未引入外部 `<link>` 请求，静态导出与 Web 模式共用同一套渲染。
2. **替换高风险色** ✅ 首批已完成：KPI tone 数值色、`.badge-teal` / `.badge-amber` 切到 `*-text` 合规档；命中号与命中池硬编码文字色改用 Component 令牌。`.muted` 系列 12px 说明文字由 `--muted → --color-text-muted → --ink-500` 别名链自动修复，**无需改动任一组件规则**。原始状态色保留为 `*-fill`，仅用于 `.kpi-card.*::before` 等图形（fill 与 text 分离）。
3. **组件层收敛** ✅ 第三批已完成：把 `_BASE_CSS` 与 `assessment.html` 组件规则（`:root` 兜底块除外）中的全部 hex / rgba 字面量收敛为 Component 令牌；新增 80 个 Primitive 原子与 129 个 `--fx-*` Component 令牌，原有 `--header-bg` / `--kpi-bg` / `--ball-*` / `--rate-*` / `--brand-gradient` 等组件令牌被实际启用。渐变、阴影、晕光、光泽、扫掠锥等以组合令牌整体替换，组件规则不再自行拼装色值。展开 `var()` 后，看板 131 个、报告 122 个色值与改前**逐项一致**，关键合规链（`--muted` / `--color-*-text` / `--glow`）展开值不变。每批后跑 `python3 -m pytest tests/test_marksix_local.py -q` 与 `python3 -m unittest discover -s tests` 双跑。
4. **重生成快照与部署** ✅ 快照已重生成：4 个页面导航、诊断卡、动效标记完整；静态导出 911 个文件均含令牌层。提交与 Pages 部署待执行。
5. **QA 验收**：按第 8 节清单逐项检查，重点复核 520px 与 reduced-motion 两种场景。

**当前状态（Phase 3 已完成）**：`web_app.py`、`assessment.html`、`tests/test_marksix_local.py`、`README.md` 与 `design_tokens.css` / `DESIGN_SYSTEM.md` 已改动；四个站点页面（三个看板 + 评估报告）**共用同一令牌真源**，均为「`_BASE_CSS`/报告页 `:root` → 令牌层后加载覆盖」结构。第三批后组件 CSS 实现严格三层引用：`组件规则 → Component(→ Semantic) → Primitive`，`:root` 兼容兜底块与注释之外不再出现写死色值；文件缺失时旧 `:root` 仍提供基础兜底。

- **首批实测 9 组 AA 正文**：KPI teal 5.00:1、amber 5.22:1、red 5.46:1、badge-teal 4.55:1、badge-amber 4.79:1、muted 5.05:1（surface2 4.75:1）、命中号 9.28:1、命中池 5.70:1。
- **第二批实测 13 组 AA 正文**：报告页 muted 5.05 / 4.92 / 4.75:1、big red / thresh / target-line 5.46:1、verdict 5.10:1、kpi.alert 5.23:1、tag-red 4.70:1、tag-amber 4.79:1、tag-green 4.55:1（原 2.84:1 不达标）、tag-blue 4.93:1、Hero sub 10.93:1。深色 Hero 与图形填充色**原样保留**，未套用 `data-theme="dark"`。
- **第三批实测等价**：展开 `var()` 后看板 131 个、报告 122 个色值与改前逐项一致（仅 `#fff` ↔ `#ffffff` 等价写法）；新增 2 个收敛/等价性测试，pytest 与 unittest 双跑 **107 全过**（原 100 + 3 + 2 + 2）。尚未提交、未部署，线上 Pages 暂不受影响。

**后续可选（非阻塞）**：`assessment.html` 的部分布局尺寸仍用硬编码，可按需纳入间距/圆角令牌；深色主题正式启用后，`--alpha-*` 与组合令牌需补一套暗色覆盖。均属规范化收尾，不改变合规结论与视觉。

---

## 10. 设计 QA 流程

```
视觉走查（像素级对齐 / 8pt 节奏）
   → 对比度复测（新增色组合必须实测）
   → 状态矩阵核对
   → 断点走查（1024 / 820 / 768 / 520）
   → 键盘与 reduced-motion 走查
   → 快照回归（4 个页面 + 测试双跑）
   → 通过才进入部署；任一环节不通过则回退该批次
```

**成功指标**：组件一致性 ≥ 95% · 可访问性达 WCAG AA（4.5:1）· 交付后设计返工请求 < 10% · 组件复用有效降低设计债 · 全部目标断点表现正常。

---

## 11. 版本路线

| 版本 | 内容 |
|---|---|
| v1.0（当前） | 三层令牌、合规色阶与对比度审计、19 组件族规范、状态矩阵、WCAG AA 清单、深色主题预备、迁移与 QA 流程 |
| v1.1 | 补齐 disabled / skeleton loading / error 状态；球体白字对比度的正式解决（加深渐变或加粗描边）；CSS 令牌 JSON 导出供自动化校验 |
| v1.2 | 深色主题正式启用（`data-theme` 切换器）；组件文档站与代码单源同步 |

---

_UI Designer（像素君） · Design System v1.0 · Phase 1（令牌层 + 首批合规色）、Phase 2（深色报告页合规 + 全站共用令牌）与第三批（组件字面量收敛）均已落地_
