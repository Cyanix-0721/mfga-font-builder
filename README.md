# MFGA Font Builder

基于 [Numbersf/MakeFontsGreatAgain](https://github.com/Numbersf/MakeFontsGreatAgain)（`MFGA-SELFUSE`）的自动化字体替换与打包工具仓库。

支持**本地脚本**与 **GitHub Actions 手动 CI 触发**，可分别指定 **中文（CJK）**、**英文（Latin）**、**数字（Digits）** 的字体来源（预设直链、任意 HTTP/HTTPS 直链、本地文件夹/压缩包/单字体），自动完成字重映射或可变字体实例化、多字体子集融合、PUA 私用区冲突清理、配置校验与 Magisk / KernelSU / APatch 模块打包。

## 核心特性

- **中 / 英 / 数独立选源**：支持全套统一替换（如全部使用 MiSans），也支持混搭（例如 `中文=MiSans` + `英文=Roboto` + `数字=JetBrains Mono`），或仅替换英文/数字而保留 MFGA 默认中文兜底。
- **多种输入方式**：
  - 内置预设名称（`presets/fonts.json`，如 `misans`、`noto-sans-cjk-sc`、`roboto`、`inter`、`jetbrains-mono`）；MiSans L3 仅作 `cjk-fallback` 生僻字扩展（`--cjk-fallback misans-l3`），不可单独作主字体；
  - 任意 `.zip` / `.ttf` / `.otf` 直链 URL；
  - 本地目录（将字体直接放进 `fonts/cjk/`、`fonts/latin/`、`fonts/digits/`）或任意本地路径。
- **字重自动适配**：自动识别静态多字重文件（`Thin`–`Heavy` / `100`–`900`）并映射到 MFGA 所需的 `100.ttf`–`900.ttf`；若提供可变字体（Variable Font，含 `wght` 轴），自动使用 `fontTools` 精确实例化 100–900 整百字重。
- **PUA 冲突自动清理**：默认剔除主字体中的私用区（`U+E000–U+F8FF`、`U+F0000–U+FFFFD`、`U+100000–U+10FFFD`）码位映射，避免覆盖 MFGA 内置的 `Private-UseTest.ttf`、`ZUno-Number.ttf` 等图标与编码显示。
- **本地 + CI 双模式**：提供跨平台本地脚本（`build.sh` / `build.ps1` / `scripts/build.py`）与开箱即用的 GitHub Actions 手动触发工作流（`.github/workflows/build-mfga.yml`）。

## 常见字体获取与选源参考

| 字体 | 授权说明 | 使用方式 |
| :--- | :--- | :--- |
| **MiSans** | 免费商用（小米） | 直接填预设 `misans` |
| **MiSans L3** | 免费商用（小米） | 生僻字扩展，仅 Regular 单字重，不可单独作主字体；用 `--cjk-fallback misans-l3` 叠加补缺 |
| **Google Noto Sans CJK SC** | SIL OFL 1.1 开源 | 直接填预设 `noto-sans-cjk-sc`（Android 默认中文） |
| **Google Noto Serif CJK SC** | SIL OFL 1.1 开源 | 直接填预设 `noto-serif-cjk-sc`（思源宋体简体中文，可变 TTF） |
| **霞鹜文楷（LXGW WenKai / GB）** | SIL OFL 1.1 开源 | 直接填预设 `lxgw-wenkai` 或 `lxgw-wenkai-gb`（大陆规范字形），静态 3 字重 |
| **Google Roboto** | Apache 2.0 / OFL 开源 | 直接填预设 `roboto`（Android 默认拉丁/数字） |
| **Google Sans / Google Sans Flex** | SIL OFL 1.1 开源 | 直接填预设 `google-sans` 或 `google-sans-flex`（可变 TTF） |
| **SN Pro** | SIL OFL 1.1 开源 | 直接填预设 `sn-pro`（类 SF Pro Rounded 圆润无衬线拉丁/数字，可变 TTF） |
| **Vercel Geist Sans** | SIL OFL 1.1 开源 | 直接填预设 `geist`（现代极简几何无衬线拉丁/数字，可变 TTF） |
| **Maple Mono** | SIL OFL 1.1 开源 | 直接填预设 `maple-mono`（圆角等宽拉丁/数字，可变 TTF） |
| **HarmonyOS Sans** | 免费商用（华为，非开源协议） | 从 [华为开发者联盟设计资源页](https://developer.huawei.com/consumer/cn/design/resource-V1/) 下载字体包放入 `fonts/cjk/`（或传直链） |

## 目录结构

```text
mfga-font-builder/
├── .github/workflows/build-mfga.yml   # GitHub Actions 手动 CI 打包工作流
├── presets/fonts.json                 # 内置字体源预设（可扩展）
├── fonts/
│   ├── cjk/                           # 放本地中文字体（TTF/OTF/VF 或 ZIP）
│   ├── cjk-fallback/                  # 放本地中文回落补缺字体（仅补主字体缺失码位）
│   ├── latin/                         # 放本地英文字体
│   └── digits/                        # 放本地数字字体
├── scripts/
│   ├── build.py                       # 主入口 CLI
│   ├── font_ops.py                    # 字重识别、VF 实例化、子集裁剪、多字体融合、PUA 清理
│   └── mfga_pack.py                   # MFGA 基准包拉取、替换、配置修改、打包与校验
├── tests/test_pipeline.py             # 离线单元测试与端到端合成测试
├── build.sh                           # Linux / macOS 一键脚本
├── build.ps1                          # Windows PowerShell 一键脚本
└── requirements.txt                   # Python 依赖
```

## 快速开始（本地运行）

环境要求：Python 3.10+。推荐用 [uv](https://docs.astral.sh/uv/) 管理依赖：下文 `uv run --with-requirements requirements.txt ...` 会自动装好依赖，无需手动建虚拟环境。`build.sh` / `build.ps1` 优先走 uv，找不到 uv 时回退到本地 `.venv` + `pip`。

### 1. 使用预设直链（例如全套 MiSans 或 Google 默认组合）

Linux / macOS：
```bash
# 全套 MiSans
./build.sh --cjk misans --latin follow-cjk --digits follow-latin --module-name "MFGA MiSans"

# Google 默认组合（Noto Sans CJK SC + Roboto）
./build.sh --cjk noto-sans-cjk-sc --latin roboto --digits follow-latin --module-name "MFGA Google Default"
```

Windows PowerShell：
```powershell
.\build.ps1 --cjk misans --latin follow-cjk --digits follow-latin --module-name "MFGA MiSans"
```

### 2. 中 / 英 / 数混搭（直链 + 本地混合）

例如：将下载好的 HarmonyOS Sans 放入 `fonts/cjk/`，英文用 `roboto`，数字用自定义直链：

```bash
uv run --with-requirements requirements.txt python scripts/build.py \
  --cjk local \
  --latin roboto \
  --digits https://example.com/MyDigits-VF.ttf \
  --module-name "MFGA Harmony Mix"
```

### 3. 仅替换英文和数字，保留 MFGA 原中文兜底

```bash
uv run --with-requirements requirements.txt python scripts/build.py \
  --cjk keep \
  --latin roboto \
  --digits follow-latin \
  --module-name "MFGA Roboto Latin"
```

### 4. 使用本地已下载好的 MFGA 基准包（完全离线构建）

将 `MFGA-SELFUSE-*.zip` 下载到本地后，配合本地字体目录离线构建：

```bash
uv run --with-requirements requirements.txt python scripts/build.py \
  --mfga-source ./MFGA-SELFUSE-17.1.2.12-18-alpha2.zip \
  --cjk ./fonts/cjk \
  --latin follow-cjk \
  --digits follow-latin
```

打包完成后的模块位于 `dist/` 目录，同时附带 `build-report.json` 记录字重映射与校验信息，并默认渲染一张多字重样本预览图 `preview.png`（含 `100–900` 字重梯度、浅色/深色对比与中文回落抽样）。

### 5. 叠加中文回落补缺字体（可选）

支持传入任意补缺字体（如 `misans-l3` 生僻字扩展、`noto-sans-cjk-sc`、`misans`、`local` 读取 `fonts/cjk-fallback/` 或任意直链）：只补主字体缺失的码位（`fallback_cmap - main_cmap`），不会覆盖主字体已有的字形与字重。脚本取 400 单字重生成独立的 `CustomCJK-Fallback.ttf`，挂到 `fonts.xml` 末尾的 `<family lang="zh">` 节点。

```bash
# MiSans 主字体 + MiSans L3 生僻字补缺
uv run --with-requirements requirements.txt python scripts/build.py \
  --cjk misans \
  --cjk-fallback misans-l3 \
  --latin follow-cjk \
  --digits follow-latin \
  --module-name "MFGA MiSans + L3"

# 本地小字库中文字体 + Noto Sans CJK SC 补缺
uv run --with-requirements requirements.txt python scripts/build.py \
  --cjk local \
  --cjk-fallback noto-sans-cjk-sc \
  --latin follow-cjk \
  --digits follow-latin \
  --module-name "MFGA Local + Noto Fallback"
```

## 使用 GitHub Actions 手动 CI 打包

1. 将本仓库推送到你自己的 GitHub 仓库（如需使用本地字体，也可先将字体文件提交到 `fonts/cjk/`、`fonts/latin/` 或 `fonts/digits/`，注意版权许可）。
2. 打开仓库的 **Actions** → 选择 **Build Custom MFGA Font Module** → 点击 **Run workflow**。
3. 在表单中填写参数：
   - `mfga_source` / `custom_mfga_url`：下拉选 `latest-selfuse`（默认，自动拉取上游最新 `MFGA-SELFUSE` 资产）或 `latest`；如需指定 Release `.zip` 直链，填在 `custom_mfga_url`（非空时覆盖下拉框）。
   - `cjk_source` / `custom_cjk_url`：下拉选预设名（`misans`、`noto-sans-cjk-sc`、`noto-serif-cjk-sc`、`lxgw-wenkai`、`lxgw-wenkai-gb`）、`local`（读取 `fonts/cjk/`）或 `keep`（不替换中文）；如需自定义直链，填在 `custom_cjk_url`。
   - `cjk_fallback_source` / `custom_cjk_fallback_url`：下拉选 `none`（默认）、`misans-l3`、`noto-sans-cjk-sc`、`noto-serif-cjk-sc`、`misans`、`lxgw-wenkai`、`lxgw-wenkai-gb`、`local`（读取 `fonts/cjk-fallback/`），或填自定义直链；仅补主字体缺失码位，不改主字重。
   - `latin_source` / `custom_latin_url`：下拉选 `follow-cjk`、预设名（`google-sans-flex`、`google-sans`、`roboto`、`inter`、`sn-pro`、`geist`、`maple-mono`、`misans`、`jetbrains-mono`）、`local` 或 `keep`；如需自定义直链，填在 `custom_latin_url`。
   - `digits_source` / `custom_digits_url`：下拉选 `follow-latin`、`follow-cjk`、预设名（`google-sans-flex`、`google-sans`、`roboto`、`jetbrains-mono`、`inter`、`sn-pro`、`geist`、`maple-mono`、`misans`）、`local` 或 `keep`；如需自定义直链，填在 `custom_digits_url`。
   - `mono_source` / `custom_mono_url`：选填独立等宽字体位（`keep`、`maple-mono`、`jetbrains-mono`、`local` 读取 `fonts/mono/` 或自定义直链），精准替换 `fonts.xml` 的 `monospace` 家族，不影响正文。
   - `include_italic`：默认勾选，优先挂载字体包自带的独立斜体文件，否则对含 `ital`/`slnt` 轴的英数/等宽 VF 自动派生真斜体。
   - `module_name`：留空或填 `auto`（默认）时按所选字体组合自动生成（如 `MFGA MiSans + MiSans L3 + Google Sans Flex`），也可手动填写自定义名称；构建摘要会同步写入 `module.prop` 的 `description`。
   - `prefer_vf`：默认勾选（所选字体源均为 VF 时直接输出真 VF 模块并改写 `fonts.xml`）。
   - `vf_axes`：选填，自定义非 `wght` 可变轴坐标（如给 `google-sans-flex` 开圆角填 `ROND=100`，或按角色写 `latin:ROND=100;digits:ROND=0`；不含该轴的字体会自动忽略）。
   - `align_metrics` / `metrics_adjust`：`align_metrics` 默认勾选（自动同步英数层行高到主中文，避免跳变/裁字）；`metrics_adjust` 选填缩放与基线微调（如 `latin_scale=0.95`、`latin_scale=auto` 或 `latin_scale=0.95,digits_y=-2`）。
   - `strip_pua`：默认勾选（清理私用区冲突）。
   - `publish_release`：勾选后会自动创建 GitHub Release 并挂载打包好的 `.zip`（默认仅作为 Workflow Artifact 保留）。
4. 运行完成后，在当前 Workflow Run 页面的 **Artifacts** 区域下载模块 `.zip` 与独立的 `preview.png` 样本预览图（若勾选 `publish_release`，预览图也会直接显示在 Release 说明里）。

## 常用参数说明（`scripts/build.py`）

| 参数 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `--mfga-source` | `latest-selfuse` | `latest-selfuse`、`latest`、直链 URL 或本地 `.zip` 路径 |
| `--cjk` | `misans` | 预设名、`local`、`keep`、本地路径或直链 URL |
| `--cjk-fallback` | 无 | 可选中文回落补缺来源（如 `misans-l3`、`noto-sans-cjk-sc`、`misans`、`local` 读取 `fonts/cjk-fallback/`、本地路径或直链 URL）；仅取 400 单字重补主字体缺失码位，不改主字重 |
| `--latin` | `follow-cjk` | `follow-cjk`、预设名、`local`、本地路径或直链 URL |
| `--digits` | `follow-latin` | `follow-latin`、预设名、`local`、本地路径或直链 URL |
| `--mono` | `keep` | 可选独立等宽字体位（`keep`、`maple-mono`、`jetbrains-mono`、`local` 读取 `fonts/mono/`、本地路径或直链 URL）；替换 `fonts.xml` 的 `<family name="monospace">` |
| `--include-italic` / `--no-italic` | 开启 | 自动挂载独立斜体文件，或对含 `ital`/`slnt` 轴的英数/等宽 VF 派生真斜体 |
| `--digits-include-punct` | `false` | 独立数字字体是否同时接管 `. , : % + -` 等数字常用符号 |
| `--prefer-vf` | `false`（CI 默认 `true`） | 当目录内同时存在静态字重和可变字体时，优先使用可变字体（静态模式下按命名实例映射坐标） |
| `--output-vf` | `false`（CI 随 `prefer_vf` 默认开启） | 开启通用分层挂载并改写 `fonts.xml`：支持全 VF、VF+静态混搭（如霞鹜文楷 + SN Pro）及 OTF+TTF 混搭，静态层按实际字重去重输出；取消勾选则输出传统静态 `100.ttf`–`900.ttf`（供 WebUI 符号上色使用） |
| `--vf-axes` | 无 | 自定义非 `wght` 可变轴（如 `ROND=100,opsz=18` 或 `latin:ROND=100;digits:ROND=0`；也可分角色用 `--cjk-axes`、`--latin-axes`、`--digits-axes`） |
| `--align-metrics` / `--no-align-metrics` | 开启 | 分层模式下按主中文字体 `hhea` / `OS/2` 比例对齐英数层垂直行高与度量 |
| `--metrics-adjust` | 无 | 紧凑缩放/基线参数（如 `latin_scale=0.95,digits_y=-2`；也可分项用 `--latin-scale`、`--digits-scale`、`--latin-y-offset`、`--digits-y-offset`，缩放支持 `auto` 或 `0.5..2.0`，偏移 `-25..25`%） |
| `--keep-pua` | `false` | 保留主字体原有私用区（PUA）码位（默认自动清理） |
| `--module-name` | `auto` | 写入 `module.prop` 的模块显示名称（`auto` 或留空时按实际组合自动命名） |
| `--module-description` | 自动摘要 | 可选覆盖 `module.prop` 的 `description`（默认写入 `[VF/Static] CJK / Latin / Digits / Base` 单行摘要） |
| `--keep-update-json` | `false` | 保留 `module.prop` 中的 `updateJson`（默认移除，防止被上游在线更新覆盖） |
| `--no-preview` | `false` | 跳过生成 `dist/preview.png` 多字重样本预览图 |
| `--output-dir` | `dist` | 输出目录 |

## 刷入与使用提示

- 在 Magisk / KernelSU / APatch 中刷入生成的 `.zip` 并重启。
- 若需覆盖 Google 系应用，请在管理器中点击「操作」（`action.sh`）或打开 WebUI 执行屏蔽 GMS 字体。
- ColorOS 等定制系统部分自带应用需在系统字体设置中启用 **Roboto** 后才能被模块接管。
- Android 12+ 设备可直接在 MFGA WebUI 的「字体工作台」实时微调全局字重。

## 许可说明

本构建脚本仓库采用 MIT License。各上游字体及 MFGA 模块本体遵循其各自原有许可协议（详见对应项目主页）。
