# AGENTS.md — mfga-font-builder

Automated builder that replaces primary fonts (`100.ttf`–`900.ttf`) inside upstream [MFGA](https://github.com/Numbersf/MakeFontsGreatAgain) (`MFGA-SELFUSE`) Magisk/KSU/APatch modules.

## Running & Testing

- Run commands and tests via `uv`:
  ```bash
  uv run --with-requirements requirements.txt python -m unittest discover -s tests -v
  ```
- On Windows sandboxes where the default uv cache fails with `os error 5`, pass `--cache-dir .uv-cache` (already in `.gitignore`).
- Keep `tests/test_pipeline.py` offline and limited to `requirements.txt` packages (`fonttools`, `brotli`, `requests`, `pillow` — no `pyyaml`).
- `scripts/font_preview.py` renders `dist/preview.png` via Pillow with `cmap`-layered baseline alignment (`anchor="ls"`) and VF `wght` axis control; preview errors warn and never block module packaging (`--no-preview` skips).

## Font Pipeline Invariants (`scripts/font_ops.py`)

- **Variable Font instantiation**: pin all non-`wght` axes to `defaultValue` and reuse clamped `wght` instances. Leaving non-`wght` axes unpinned causes severe GPOS `OTLOffsetOverflowError` serialization stalls.
- **Layered / Hybrid output mode (`--output-vf`)**: decouples role layers in `fonts.xml` so full VF (`variable-font`), VF + static mixes (`hybrid-layered`), and deduplicated static layers (`static-layered`, including CFF `.otf` + TrueType `.ttf` mixes) all work without `Merger`. VF layers stay single-axis (`wght`) with non-standard axes normalized (`fvar`+`avar`+`STAT`); static layers emit one file per unique weight and keep original `.otf`/`.ttf` extensions; unused upstream `100.ttf`–`900.ttf` are removed when `replace_cjk=True`. (Omitting `--output-vf` preserves legacy static `100.ttf`–`900.ttf` merging for MFGA WebUI `recolor_glyph.sh`.)
- **Multi-source merging**: `fontTools.merge.Merger` requires matching outline flavors (all TrueType `glyf` or all CFF) and matching UPM (normalized to the primary CJK font via `scale_upem`). Always drop `["vhea", "vmtx", "VORG", "DSIG"]` during merge so mismatched vertical tables do not raise `TypeError`.
- **PUA cleanup**: strip PUA (`U+E000–U+F8FF`, `U+F0000–U+FFFFD`, `U+100000–U+10FFFD`) by default so main weights never shadow MFGA's built-in icon/number fonts (`Private-UseTest.ttf`, `ZUno-Number.ttf`).
- **CJK fallback (`--cjk-fallback`)**: single-weight extension fonts like `misans-l3` (Regular only) must be passed via `--cjk-fallback`, never as the main CJK source. `resolve_single_weight` + `build_cjk_fallback_font` extracts weight `400`, subsets `fallback_cmap - main_cmap` into standalone `CustomCJK-Fallback.ttf`, and appends a `<family lang="zh">` node at the end of `fonts.xml` without touching `100.ttf`–`900.ttf`.

## Presets, Downloads & Packaging (`presets/fonts.json`, `scripts/mfga_pack.py`)

- **Immutable preset URLs & dynamic latest resolution**: prefer pinned release archives (`releases/download/<tag>/...`) over mutable branch paths whose filenames embed variation axes (e.g. `google/fonts/main/...[axes].ttf`) or `/releases/latest/download/<versioned-filename>` URLs. For GitHub Releases presets, pair `github_repo` + exact `asset_regex` with the pinned `url` fallback (`resolve_preset_download_url` in `scripts/mfga_pack.py`). `scripts/check_presets.py` and `.github/workflows/check-presets.yml` verify all preset URLs and latest rules weekly.
- **GitHub token scope**: attach `Authorization: Bearer $GITHUB_TOKEN` only when `urlparse(url).hostname == "api.github.com"`. Sending a repo-scoped Actions `GITHUB_TOKEN` to public `github.com/.../releases/download/...` URLs returns HTTP 401/404.
- **Update safety**: strip `updateJson` from `module.prop` by default (`--keep-update-json` overrides) so upstream MFGA updates do not overwrite custom fonts.
- **Font licensing**: keep commercial or non-redistributable fonts (e.g. HarmonyOS Sans, Tsukushi A Round Gothic) out of git; supply them locally via `fonts/{cjk,cjk-fallback,latin,digits,mono}/` and `local`.

## Context Pointers

- Adding or updating built-in font presets → read `presets/fonts.json`.
- Changing CLI options or end-to-end build flow → read `scripts/build.py` and `README.md`.
- Changing CI inputs, artifacts, or release steps → read `.github/workflows/build-mfga.yml`; keep GitHub Actions on Node.js 24+ major versions (`@v7`+).

## Commits

- Follow Conventional Commits with Chinese descriptions (e.g. `fix: ...`, `feat: ...`, `docs: ...`).
