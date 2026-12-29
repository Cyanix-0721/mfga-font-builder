# 本地字体放置说明

将你自己的字体文件（`.ttf` / `.otf` / 可变字体 `*VF*.ttf` 或包含字体的 `.zip` 压缩包）直接放入对应子目录：

- `fonts/cjk/`：中文字体（搭配 `--cjk local` 或 CI 中 `cjk_source: local`）
- `fonts/cjk-fallback/`：中文回落补缺字体（搭配 `--cjk-fallback local` 或 CI 中 `cjk_fallback_source: local`，仅补主字体缺失码位）
- `fonts/latin/`：英文字体（搭配 `--latin local` 或 CI 中 `latin_source: local`）
- `fonts/digits/`：数字字体（搭配 `--digits local` 或 CI 中 `digits_source: local`）

脚本会自动识别文件名中的字重（如 `Thin`、`Light`、`Regular`、`Medium`、`SemiBold`、`Bold`、`Heavy` 或 `100`–`900`）或自动实例化可变字体为 `100.ttf`–`900.ttf`。

> 注意：`.gitignore` 默认忽略放入这些子目录的字体二进制文件，防止误提交受版权保护的商用字体到公开仓库。如果你需要在私有仓库中通过 GitHub Actions 使用本地字体，请使用 `git add -f fonts/...` 强制提交。
