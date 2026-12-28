# HANDOFF — MFGA Font Builder

本文档供接手本仓库的开发者或 AI Agent / Harness 快速了解项目现状、已验证内容、已知限制与后续联调步骤。

## 1. 仓库目标

基于 [Numbersf/MakeFontsGreatAgain](https://github.com/Numbersf/MakeFontsGreatAgain)（推荐 `MFGA-SELFUSE`）自动替换主字体并重新打包为 Magisk / KernelSU / APatch 可刷入 `.zip` 模块：

- 支持 **本地脚本**（`build.sh` / `build.ps1` / `scripts/build.py`）与 **GitHub Actions 手动 CI**（`.github/workflows/build-mfga.yml`）。
- 支持 **中文（CJK）/ 英文（Latin）/ 数字（Digits）独立选源**：内置预设名、HTTP/HTTPS 直链、本地文件夹（`fonts/cjk/`、`fonts/latin/`、`fonts/digits/`）、本地单文件/ZIP、`follow-cjk`、`follow-latin`、`keep`。
- 自动完成静态字重 10→9 映射或 Variable Font（`wght` 轴）实例化、PUA 私用区冲突清理、UPM 归一化、子集裁剪与融合、`module.prop` 修补及 ZIP 完整性校验。

## 2. 目录与核心模块

| 路径 | 职责 |
| :--- | :--- |
| `presets/fonts.json` | 内置字体直链预设表 |
| `scripts/font_ops.py` | 字重识别、VF 实例化、PUA 清理、UPM 缩放、子集裁剪、`fontTools.merge.Merger` 融合 |
| `scripts/mfga_pack.py` | MFGA Release API / `update2.json` 拉取、字体目录定位、`module.prop` 修改、XML 校验、打包 |
| `scripts/build.py` | CLI 主入口，输出 `dist/*.zip` 与 `dist/build-report.json` |
| `.github/workflows/build-mfga.yml` | 手动触发 CI 工作流（默认上传 Artifact，可选发布 Release） |
| `tests/test_pipeline.py` | 离线单元测试 |
| `fonts/{cjk,latin,digits}/` | 本地字体投放目录 |

## 3. 内置预设与目标字体清单

| 预设名 | 适用角色 | 授权 | 说明 |
| :--- | :--- | :--- | :--- |
| `misans` | `cjk`, `latin`, `digits` | 小米免费商用 | MiSans 静态 10 字重（`hyperos.mi.com/font-download/MiSans.zip`） |
| `misans-l3` | `cjk-fallback` | 小米免费商用 | MiSans L3 生僻字扩展（仅 Regular 单字重，不可单独作主字体；用 `--cjk-fallback misans-l3` 叠加补缺） |
| `noto-sans-cjk-sc` | `cjk` | SIL OFL 1.1 | Google Noto Sans CJK SC 可变 TTF |
| `google-sans` | `latin`, `digits` | SIL OFL 1.1 | Google Sans 三轴可变 TTF（`GRAD,opsz,wght`） |
| `google-sans-flex` | `latin`, `digits` | SIL OFL 1.1 | Google Sans Flex 六轴可变 TTF（`GRAD,ROND,opsz,slnt,wdth,wght`） |
| `roboto` | `latin`, `digits` | 开源 | Google Roboto 可变字体 |
| `inter` | `latin`, `digits` | SIL OFL 1.1 | Inter 4.1 |
| `jetbrains-mono` | `latin`, `digits` | SIL OFL 1.1 | JetBrains Mono 2.304 |

未内置但常见的字体：
- **HarmonyOS Sans**（华为免费商用，非开源协议）：从华为开发者联盟设计资源页下载后放入 `fonts/cjk/`，运行时 `--cjk local`。
- **筑紫A丸（Tsukushi A Round Gothic）**：Fontworks 商业版权字体，Apple 预装授权仅限 macOS/iOS，**勿提交到公开仓库**。

## 4. 已完成验证（离线环境）

- `presets/fonts.json` 与 `.github/workflows/build-mfga.yml` 语法校验通过。
- `uv run --with-requirements requirements.txt python -m unittest discover -s tests -v` 单元测试通过。
- E2E 合成测试 1（单源统一替换）与 E2E 合成测试 2（中 / 英 / 数混搭替换，含 `OS/2.usWeightClass` 与 `cmap` 检查）均通过。
- CJK fallback 离线测试通过：主字体 `100.ttf`–`900.ttf` 的字形与 `OS/2.usWeightClass` 不被覆盖，缺失生僻字码位补齐，`fonts.xml` 可被 `xml.etree.ElementTree` 正常解析。
- **未在当前离线环境验证项**：真实外网下载直链与真实 `MFGA-SELFUSE` 压缩包联调。

## 5. 接手后建议立即执行的联调命令

Python 依赖统一走 uv（无需手动 `pip install`，`build.sh` / `build.ps1` 已优先调用 `uv run`）：

```bash
uv run --with-requirements requirements.txt python -m unittest discover -s tests -v

# 1) 全套 MiSans
./build.sh --cjk misans --latin follow-cjk --digits follow-latin --module-name "MFGA MiSans"

# 2) MiSans 中文 + Google Sans 英文与数字
./build.sh --cjk misans --latin google-sans --digits follow-latin --prefer-vf --module-name "MFGA MiSans + Google Sans"

# 3) Google 默认组合（Noto Sans CJK SC + Roboto）
./build.sh --cjk noto-sans-cjk-sc --latin roboto --digits follow-latin --prefer-vf --module-name "MFGA Google Default"

# 4) MiSans + MiSans L3 生僻字兜底（L3 只补主字体缺失码位）
./build.sh --cjk misans --cjk-fallback misans-l3 --latin follow-cjk --digits follow-latin --module-name "MFGA MiSans + L3"
```

> 若 uv 默认缓存目录不可写（本机沙箱下报 `拒绝访问 (os error 5)`），给 `uv run` 加 `--cache-dir .uv-cache`（该目录已在 `.gitignore` 中忽略），或设置环境变量 `UV_CACHE_DIR=.uv-cache`。

## 6. 已知坑与设计约束

- **MiSans L3 不能当主字体**：它只有 Regular 单字重。要用 `--cjk-fallback misans-l3`：按 `fallback_cmap - main_cmap` 只切出主字体没有的码位，生成独立 `MiSansL3-Fallback.ttf` 并挂到 `fonts.xml` 末尾的 `<family lang="zh">` 节点；找不到 `fonts.xml` 会报错。主字体 `100.ttf`–`900.ttf` 的字形与 `OS/2.usWeightClass` 不受影响。
- **合并 `vhea`/`vmtx` 报错**：CJK 字体与拉丁字体竖排表不一致时 `fontTools.merge.Merger` 会触发 `TypeError`，已在 `scripts/font_ops.py` 通过 `drop_tables=["vhea", "vmtx", "VORG", "DSIG"]` 规避。
- **PUA 冲突**：主字体若保留私用区码位会覆盖 MFGA 内置 `Private-UseTest.ttf` / `ZUno-Number.ttf`，默认开启清理（可用 `--keep-pua` 关闭）。
- **防止在线更新覆盖**：默认移除 `module.prop` 中的 `updateJson`（可用 `--keep-update-json` 保留）。
- **VF 非 `wght` 轴固定为默认值**：实例化时除 `wght` 外的轴（如 `opsz` / `GRAD` / `ROND`）统一固定到 `defaultValue`，输出纯静态字体；同一目标字重 clamp 到相同 `wght` 时复用同一次实例化。`100.ttf`–`900.ttf` 采用最多 4 进程并行构建（`build_weight_fonts(max_workers=...)` 可调）。如需为 `ROND` 等轴指定非默认值，可在 `scripts/font_ops.py` 的 `pin_axes` 中覆盖。
