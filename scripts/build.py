#!/usr/bin/env python3
"""CLI entrypoint for MFGA Font Builder (local or GitHub Actions CI)."""

from __future__ import annotations

import argparse
import json
import logging
import re
import shutil
import sys
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import unquote

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from font_ops import (
    TARGET_WEIGHTS,
    build_cjk_fallback_font,
    build_layered_fonts,
    build_mono_layer,
    build_weight_fonts,
    compute_auto_scale_factor,
    parse_metrics_adjust_spec,
    parse_role_vf_axes,
    parse_scale_value,
    parse_vf_axes_spec,
    parse_y_offset_value,
    resolve_role_layer,
    resolve_role_weights,
    resolve_single_weight,
)
from font_preview import generate_preview_image
from mfga_pack import (
    download_file,
    fetch_or_locate_mfga_zip,
    inject_fonts_and_pack,
    inject_layered_fonts_and_pack,
    resolve_preset_download_url,
    slugify_name,
)

logging.basicConfig(
    level=logging.INFO,
    format="[%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("mfga.build")


def load_presets(presets_file: Path) -> Dict[str, dict]:
    if not presets_file.is_file():
        return {}
    return json.loads(presets_file.read_text(encoding="utf-8"))


def build_output_zip_name(module_name: str) -> str:
    """Build output zip filename from module_name without appending MFGA version suffix."""
    return f"{slugify_name(module_name)}.zip"


_FONT_LABEL_EXTS = (".zip", ".ttf", ".otf", ".ttc")


def _clean_stem_label(name: str) -> str:
    base = name.strip()
    lower = base.lower()
    for ext in _FONT_LABEL_EXTS:
        if lower.endswith(ext):
            base = base[: -len(ext)]
            break
    base = re.sub(r"[_-]+", " ", base)
    return re.sub(r"\s+", " ", base).strip()


def _first_font_label_in_dir(directory: Path) -> Optional[str]:
    if not directory.is_dir():
        return None
    for entry in sorted(directory.iterdir()):
        if entry.is_file() and entry.name != ".gitkeep" and entry.suffix.lower() in _FONT_LABEL_EXTS:
            label = _clean_stem_label(entry.name)
            if label:
                return label
    return None


def format_source_label(
    spec: Optional[str],
    presets: Dict[str, dict],
    resolved_path: Optional[Path] = None,
) -> Optional[str]:
    """Return a concise human-readable font source label for auto naming and descriptions."""
    if spec is None:
        return None
    clean = spec.strip()
    lower = clean.lower()
    if lower in {"", "keep", "none"}:
        return None
    if lower in presets:
        return str(presets[lower].get("display_name") or lower)
    if lower == "local":
        if resolved_path is not None and resolved_path.is_dir():
            found = _first_font_label_in_dir(resolved_path)
            if found:
                return found
        return "Local"
    if lower.startswith(("http://", "https://")):
        fname = unquote(clean.split("?", 1)[0].rsplit("/", 1)[-1])
        return _clean_stem_label(fname) or "Custom"
    if resolved_path is not None and resolved_path.is_dir():
        return _first_font_label_in_dir(resolved_path) or _clean_stem_label(resolved_path.name) or "Local"
    return _clean_stem_label(Path(clean).name) or "Custom"


def resolve_module_name(
    requested: Optional[str],
    *,
    cjk_label: Optional[str],
    cjk_fallback_label: Optional[str],
    latin_label: Optional[str],
    digits_label: Optional[str],
) -> str:
    """Resolve explicit module name or auto-compose a deduplicated MFGA name from active sources."""
    req = (requested or "").strip()
    if req and req.lower() != "auto":
        return req

    if cjk_label is None:
        if latin_label and digits_label and latin_label.lower() != digits_label.lower():
            return f"MFGA {latin_label} + {digits_label} Latin"
        if latin_label:
            return f"MFGA {latin_label} Latin"
        if digits_label:
            return f"MFGA {digits_label} Digits"
        return "MFGA Custom Font"

    parts: List[str] = []
    seen: set[str] = set()
    for lbl in (cjk_label, cjk_fallback_label, latin_label, digits_label):
        if not lbl:
            continue
        key = lbl.lower()
        if key not in seen:
            seen.add(key)
            parts.append(lbl)
    return f"MFGA {' + '.join(parts)}" if parts else "MFGA Custom Font"


def _format_axis_num(val: float) -> str:
    if abs(val - round(val)) < 1e-6:
        return str(int(round(val)))
    return f"{val:.2f}".rstrip("0").rstrip(".")


def resolve_effective_role_axes(
    global_axes: Dict[str, float],
    role_scoped_axes: Dict[str, Dict[str, float]],
    explicit_role_axes: Dict[str, Dict[str, float]],
    lat_follow: Optional[str],
    dig_follow: Optional[str],
) -> Dict[str, Dict[str, float]]:
    """Compute effective custom VF axes per role respecting follow-* inheritance and overrides."""
    cjk_axes = {
        **global_axes,
        **role_scoped_axes.get("cjk", {}),
        **explicit_role_axes.get("cjk", {}),
    }
    lat_base = cjk_axes if lat_follow == "follow-cjk" else global_axes
    latin_axes = {
        **lat_base,
        **role_scoped_axes.get("latin", {}),
        **explicit_role_axes.get("latin", {}),
    }
    if dig_follow == "follow-latin":
        dig_base = latin_axes
    elif dig_follow == "follow-cjk":
        dig_base = cjk_axes
    else:
        dig_base = global_axes
    digits_axes = {
        **dig_base,
        **role_scoped_axes.get("digits", {}),
        **explicit_role_axes.get("digits", {}),
    }
    mono_axes = {
        **global_axes,
        **role_scoped_axes.get("mono", {}),
        **explicit_role_axes.get("mono", {}),
    }
    return {"cjk": cjk_axes, "latin": latin_axes, "digits": digits_axes, "mono": mono_axes}


def format_applied_axes_summary(
    per_role_applied: Dict[str, Dict[str, float]],
) -> Optional[str]:
    """Summarize actually applied custom non-wght VF axes concisely for descriptions and previews."""
    role_order = ("cjk", "latin", "digits", "mono")
    tag_vals: Dict[str, List[Tuple[str, float]]] = {}
    for role in role_order:
        for tag, val in (per_role_applied.get(role) or {}).items():
            tag_vals.setdefault(tag, []).append((role, float(val)))
    if not tag_vals:
        return None
    parts: List[str] = []
    for tag, entries in tag_vals.items():
        unique_vals = {_format_axis_num(v) for _, v in entries}
        if len(unique_vals) == 1:
            parts.append(f"{tag}={next(iter(unique_vals))}")
        else:
            for role, val in entries:
                parts.append(f"{role}:{tag}={_format_axis_num(val)}")
    return ", ".join(parts)


def format_metrics_summary(
    *,
    latin_scale: float,
    digits_scale: float,
    latin_y_offset: float,
    digits_y_offset: float,
) -> Optional[str]:
    """Summarize non-default scale and baseline offsets concisely for descriptions and previews."""
    parts: List[str] = []
    if abs(latin_scale - 1.0) > 1e-6:
        parts.append(f"latin={_format_axis_num(latin_scale)}")
    if abs(digits_scale - 1.0) > 1e-6 and (abs(digits_scale - latin_scale) > 1e-6 or not parts):
        parts.append(f"digits={_format_axis_num(digits_scale)}")
    if abs(latin_y_offset) > 1e-6:
        parts.append(f"latin_y={_format_axis_num(latin_y_offset)}%")
    if abs(digits_y_offset) > 1e-6 and abs(digits_y_offset - latin_y_offset) > 1e-6:
        parts.append(f"digits_y={_format_axis_num(digits_y_offset)}%")
    return ", ".join(parts) if parts else None


def build_module_description(
    *,
    build_mode: str,
    cjk_label: Optional[str],
    cjk_fallback_label: Optional[str],
    latin_label: Optional[str],
    digits_label: Optional[str],
    mfga_version: Optional[str],
    custom_description: Optional[str] = None,
    axes_summary: Optional[str] = None,
    metrics_summary: Optional[str] = None,
    mono_label: Optional[str] = None,
) -> str:
    """Build a concise single-line module.prop description summarizing the active font combo."""
    if custom_description is not None:
        cleaned = " ".join(custom_description.splitlines()).strip()
        if cleaned:
            return cleaned

    mode_tags = {
        "variable-font": "VF",
        "hybrid-layered": "Hybrid VF+Static",
        "static-layered": "Static-Layered",
    }
    mode_tag = mode_tags.get(build_mode, "Static")
    cjk_part = f"CJK: {cjk_label or 'Upstream'}"
    if cjk_fallback_label:
        cjk_part += f" (+{cjk_fallback_label})"

    if latin_label and digits_label:
        if latin_label.lower() == digits_label.lower():
            lat_dig_part = f"Latin/Digits: {latin_label}"
        else:
            lat_dig_part = f"Latin: {latin_label} | Digits: {digits_label}"
    elif latin_label:
        lat_dig_part = f"Latin: {latin_label} | Digits: Upstream"
    elif digits_label:
        lat_dig_part = f"Latin: Upstream | Digits: {digits_label}"
    else:
        lat_dig_part = "Latin/Digits: Upstream"

    segments = [f"[{mode_tag}] {cjk_part}", lat_dig_part]
    if mono_label:
        segments.append(f"Mono: {mono_label}")
    if axes_summary:
        segments.append(f"Axes: {axes_summary}")
    if metrics_summary:
        segments.append(f"Scale: {metrics_summary}")
    if mfga_version:
        segments.append(f"Base: MFGA {mfga_version}")
    return " | ".join(segments)


def _preset_download_dest(work_dir: Path, role: str, preset_name: str, url: str) -> Path:
    url_path = url.split("?", 1)[0]
    ext = ".zip" if url_path.lower().endswith(".zip") else Path(url_path).suffix or ".zip"
    return work_dir / "downloads" / f"{role}_{preset_name}{ext}"


def resolve_font_source_path(
    role: str,
    spec: str,
    presets: Dict[str, dict],
    work_dir: Path,
    *,
    resolution_log: Optional[Dict[str, object]] = None,
    release_cache: Optional[Dict[str, dict]] = None,
) -> Tuple[Optional[Path], bool]:
    """Resolve a role spec into (local Path or None, preset prefer_vf hint)."""
    spec_clean = spec.strip()
    lower = spec_clean.lower()

    if lower in {"keep", "none", ""}:
        return None, False

    if lower == "local":
        local_dir = REPO_ROOT / "fonts" / role
        if not local_dir.is_dir():
            raise FileNotFoundError(f"Local font directory not found: {local_dir}")
        return local_dir, False

    if lower in presets:
        preset = presets[lower]
        fallback_url = str(preset["url"])
        resolved_url, meta = resolve_preset_download_url(
            lower,
            preset,
            cache=release_cache,
        )
        dest = _preset_download_dest(work_dir, role, lower, resolved_url)
        if not dest.exists():
            try:
                download_file(resolved_url, dest)
            except Exception as exc:
                if resolved_url == fallback_url:
                    raise
                logger.warning(
                    "Download failed for latest preset '%s' (%s); falling back to pinned URL %s",
                    lower,
                    exc,
                    fallback_url,
                )
                dest = _preset_download_dest(work_dir, role, lower, fallback_url)
                if not dest.exists():
                    download_file(fallback_url, dest)
                meta = {
                    **meta,
                    "strategy": "pinned-fallback-after-download-error",
                    "url": fallback_url,
                    "download_error": str(exc),
                }
        if resolution_log is not None:
            resolution_log[role] = {"preset": lower, **meta}
        return dest, bool(preset.get("prefer_vf", False))

    if spec_clean.startswith(("http://", "https://")):
        fname = spec_clean.rsplit("/", 1)[-1].split("?")[0] or f"{role}_font.zip"
        dest = work_dir / "downloads" / f"{role}_{fname}"
        if not dest.exists():
            download_file(spec_clean, dest)
        return dest, False

    p = Path(spec_clean).expanduser()
    if not p.is_absolute():
        p = (Path.cwd() / p).resolve()
    if not p.exists():
        raise FileNotFoundError(
            f"Font source for '{role}' not found as preset, URL, or path: {spec_clean}"
        )
    return p, False


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build a customized MFGA Magisk/KSU font module with selectable CJK, Latin, and Digits sources."
    )
    parser.add_argument(
        "--mfga-source",
        default="latest-selfuse",
        help="MFGA base module: 'latest-selfuse', 'latest', direct .zip URL, or local .zip path.",
    )
    parser.add_argument(
        "--cjk",
        default="misans",
        help="Chinese/CJK font source: preset name, 'local' (fonts/cjk), 'keep', local path, or direct URL.",
    )
    parser.add_argument(
        "--cjk-fallback",
        default=None,
        help="Optional CJK fallback font (preset e.g. 'misans-l3', 'noto-sans-cjk-sc', 'misans', "
        "'local' for fonts/cjk-fallback, local path, or direct URL): only fills codepoints missing from main fonts.",
    )
    parser.add_argument(
        "--latin",
        default="follow-cjk",
        help="English/Latin font source: 'follow-cjk', preset name, 'local' (fonts/latin), 'keep', path, or URL.",
    )
    parser.add_argument(
        "--digits",
        default="follow-latin",
        help="Digits (0-9) font source: 'follow-latin', 'follow-cjk', preset name, 'local' (fonts/digits), 'keep', path, or URL.",
    )
    parser.add_argument(
        "--digits-include-punct",
        action="store_true",
        help="Also take numeric punctuation (+ - , . / : %%) from the independent digits font.",
    )
    parser.add_argument(
        "--prefer-vf",
        action="store_true",
        help="Prefer instantiating a Variable Font when both static and VF files exist.",
    )
    parser.add_argument(
        "--output-vf",
        action="store_true",
        help="Use layered fonts.xml mounting (true VF, hybrid VF+static, or deduplicated static layers including OTF+TTF mixes).",
    )
    parser.add_argument(
        "--vf-axes",
        default=None,
        help="Custom non-wght VF axes (e.g. 'ROND=100,opsz=18' or 'latin:ROND=100;digits:ROND=0').",
    )
    parser.add_argument(
        "--cjk-axes",
        default=None,
        help="Custom non-wght VF axes override for CJK role (e.g. 'opsz=18').",
    )
    parser.add_argument(
        "--latin-axes",
        default=None,
        help="Custom non-wght VF axes override for Latin role (e.g. 'ROND=100,opsz=18').",
    )
    parser.add_argument(
        "--digits-axes",
        default=None,
        help="Custom non-wght VF axes override for Digits role (e.g. 'ROND=0').",
    )
    parser.add_argument(
        "--mono",
        default="keep",
        help="Optional standalone monospace font for <family name='monospace'>: 'keep', preset (e.g. 'maple-mono', 'jetbrains-mono'), 'local' (fonts/mono), path, or URL.",
    )
    parser.add_argument(
        "--mono-axes",
        default=None,
        help="Custom non-wght VF axes override for Mono role.",
    )
    parser.add_argument(
        "--include-italic",
        dest="include_italic",
        action="store_true",
        default=True,
        help="Mount true italic fonts (or derive from ital/slnt VF axes on Latin/Digits/Mono) in layered mode (default: enabled).",
    )
    parser.add_argument(
        "--no-italic",
        dest="include_italic",
        action="store_false",
        help="Do not include or derive italic font faces.",
    )
    parser.add_argument(
        "--metrics-adjust",
        default=None,
        help="Compact metrics adjustments (e.g. 'latin_scale=0.95,digits_scale=1.02,latin_y=-2').",
    )
    parser.add_argument(
        "--latin-scale",
        default=None,
        help="Visual scale for Latin layer ('auto' or 0.5..2.0).",
    )
    parser.add_argument(
        "--digits-scale",
        default=None,
        help="Visual scale for Digits layer ('auto' or 0.5..2.0).",
    )
    parser.add_argument(
        "--latin-y-offset",
        default=None,
        help="Vertical baseline shift for Latin layer in %% of em (-25..25).",
    )
    parser.add_argument(
        "--digits-y-offset",
        default=None,
        help="Vertical baseline shift for Digits layer in %% of em (-25..25).",
    )
    parser.add_argument(
        "--align-metrics",
        dest="align_metrics",
        action="store_true",
        default=True,
        help="Align Latin/Digits vertical metrics (hhea/OS/2) to the primary CJK font (default: enabled).",
    )
    parser.add_argument(
        "--no-align-metrics",
        dest="align_metrics",
        action="store_false",
        help="Do not align Latin/Digits vertical metrics to the primary CJK font.",
    )
    parser.add_argument(
        "--keep-pua",
        action="store_true",
        help="Do not strip Private Use Area (PUA) codepoints from main fonts (default strips PUA).",
    )
    parser.add_argument(
        "--module-name",
        default="auto",
        help="Custom module display name written to module.prop ('auto' or empty composes from active fonts).",
    )
    parser.add_argument(
        "--module-description",
        default=None,
        help="Optional override for module.prop description (default writes a concise build summary).",
    )
    parser.add_argument(
        "--keep-update-json",
        action="store_true",
        help="Keep updateJson in module.prop (default removes it so upstream updates do not overwrite custom fonts).",
    )
    parser.add_argument(
        "--output-dir",
        default="dist",
        help="Directory for the packaged .zip and build-report.json.",
    )
    parser.add_argument(
        "--work-dir",
        default="build_work",
        help="Temporary working directory.",
    )
    parser.add_argument(
        "--clean",
        action="store_true",
        help="Clean working directory before building.",
    )
    parser.add_argument(
        "--no-preview",
        action="store_true",
        help="Skip generating dist/preview.png specimen image.",
    )
    return parser.parse_args(argv)


def _extract_upstream_cjk_preview_font(mfga_zip: Path, dest: Path) -> Optional[Path]:
    """Extract upstream MFGA 400.ttf for preview fallback when cjk=keep."""
    try:
        from fontTools.ttLib import TTFont

        with zipfile.ZipFile(mfga_zip, "r") as zf:
            candidates = [name for name in zf.namelist() if Path(name).name == "400.ttf"]
            if not candidates:
                return None
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(candidates[0]) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
        with TTFont(str(dest), lazy=True) as font:
            cmap = font.getBestCmap() or {}
            if any(0x4E00 <= cp <= 0x9FFF for cp in cmap):
                return dest
        return None
    except Exception as exc:
        logger.debug("Could not extract upstream CJK preview font: %s", exc)
        return None


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    presets = load_presets(REPO_ROOT / "presets" / "fonts.json")

    work_dir = Path(args.work_dir).resolve()
    if args.clean and work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    # 1. Resolve CJK / Latin / Digits source paths
    release_cache: Dict[str, dict] = {}
    preset_resolutions: Dict[str, object] = {}
    role_reports: Dict[str, object] = {}
    cjk_path, cjk_vf_hint = resolve_font_source_path(
        "cjk",
        args.cjk,
        presets,
        work_dir,
        resolution_log=preset_resolutions,
        release_cache=release_cache,
    )

    latin_spec = args.latin.strip().lower()
    if latin_spec == "follow-cjk":
        lat_path, lat_vf_hint = cjk_path, cjk_vf_hint
        lat_follow = "follow-cjk"
    else:
        lat_path, lat_vf_hint = resolve_font_source_path(
            "latin",
            args.latin,
            presets,
            work_dir,
            resolution_log=preset_resolutions,
            release_cache=release_cache,
        )
        lat_follow = None

    digits_spec = args.digits.strip().lower()
    if digits_spec == "follow-latin":
        dig_path, dig_vf_hint = lat_path, lat_vf_hint
        dig_follow = "follow-latin"
    elif digits_spec == "follow-cjk":
        dig_path, dig_vf_hint = cjk_path, cjk_vf_hint
        dig_follow = "follow-cjk"
    else:
        dig_path, dig_vf_hint = resolve_font_source_path(
            "digits",
            args.digits,
            presets,
            work_dir,
            resolution_log=preset_resolutions,
            release_cache=release_cache,
        )
        dig_follow = None

    if not any((cjk_path, lat_path, dig_path)):
        raise ValueError("At least one of --cjk, --latin, or --digits must specify a font source.")

    global_axes, role_scoped_axes = parse_role_vf_axes(args.vf_axes)
    explicit_role_axes = {
        "cjk": parse_vf_axes_spec(args.cjk_axes),
        "latin": parse_vf_axes_spec(args.latin_axes),
        "digits": parse_vf_axes_spec(args.digits_axes),
        "mono": parse_vf_axes_spec(args.mono_axes),
    }
    role_axes = resolve_effective_role_axes(
        global_axes,
        role_scoped_axes,
        explicit_role_axes,
        lat_follow,
        dig_follow,
    )
    applied_axes_by_role: Dict[str, Dict[str, float]] = {}

    mono_path, _mono_vf_hint = resolve_font_source_path(
        "mono",
        args.mono,
        presets,
        work_dir,
        resolution_log=preset_resolutions,
        release_cache=release_cache,
    )
    mono_label = format_source_label(args.mono, presets, mono_path)

    metrics_cfg = parse_metrics_adjust_spec(args.metrics_adjust)
    lat_scale_spec = parse_scale_value(args.latin_scale) if args.latin_scale is not None else metrics_cfg.get("latin_scale")
    dig_scale_spec = parse_scale_value(args.digits_scale) if args.digits_scale is not None else metrics_cfg.get("digits_scale")
    lat_y_explicit = args.latin_y_offset is not None or "latin_y_offset" in metrics_cfg
    dig_y_explicit = args.digits_y_offset is not None or "digits_y_offset" in metrics_cfg
    lat_y_val = parse_y_offset_value(args.latin_y_offset) if args.latin_y_offset is not None else float(metrics_cfg.get("latin_y_offset", 0.0))
    dig_y_val = parse_y_offset_value(args.digits_y_offset) if args.digits_y_offset is not None else float(metrics_cfg.get("digits_y_offset", 0.0))

    lat_scale_eff: object = lat_scale_spec if lat_scale_spec is not None else 1.0
    if dig_scale_spec is not None:
        dig_scale_eff: object = dig_scale_spec
    elif dig_follow == "follow-latin":
        dig_scale_eff = lat_scale_eff
    else:
        dig_scale_eff = 1.0

    dig_y_eff = dig_y_val if dig_y_explicit else (lat_y_val if dig_follow == "follow-latin" else 0.0)
    lat_y_eff = lat_y_val if lat_y_explicit else 0.0

    metrics_summary: Optional[str] = None
    metrics_report: Dict[str, object] = {
        "align_metrics": bool(args.align_metrics),
        "latin_scale": lat_scale_eff,
        "digits_scale": dig_scale_eff,
        "latin_y_offset": lat_y_eff,
        "digits_y_offset": dig_y_eff,
    }

    built_fonts_dir = work_dir / "built_fonts"
    cjk_fallback_report: Dict[str, object] = {}
    fallback_font_path: Optional[Path] = None
    fb_input: Optional[Path] = None

    mono_built_layer: Optional[Dict[str, object]] = None
    mono_report: Dict[str, object] = {}
    if mono_path is not None:
        mono_spec, mono_role_meta = resolve_role_layer(
            "mono",
            mono_path,
            work_dir,
            custom_axes=role_axes["mono"] or None,
            include_italic=args.include_italic,
        )
        role_reports["mono"] = mono_role_meta
        mono_built_layer, mono_report = build_mono_layer(
            out_dir=built_fonts_dir,
            mono_layer=mono_spec,
            strip_pua=not args.keep_pua,
        )
        if mono_report.get("custom_axes_applied"):
            applied_axes_by_role["mono"] = dict(mono_report["custom_axes_applied"])
    else:
        role_reports["mono"] = {"mode": "keep-upstream"}

    cjk_label = format_source_label(args.cjk, presets, cjk_path)
    latin_label = cjk_label if lat_follow == "follow-cjk" else format_source_label(args.latin, presets, lat_path)
    if dig_follow == "follow-latin":
        digits_label = latin_label
    elif dig_follow == "follow-cjk":
        digits_label = cjk_label
    else:
        digits_label = format_source_label(args.digits, presets, dig_path)

    # 2. Generic layered mode (true VF, hybrid VF+static, or deduplicated static layers)
    use_layered = bool(args.output_vf)
    built_layers: List[Dict[str, object]] = []
    if use_layered:
        cjk_layer_spec = None
        lat_layer_spec = None
        dig_layer_spec = None

        if cjk_path is not None:
            cjk_layer_spec, role_reports["cjk"] = resolve_role_layer(
                "cjk",
                cjk_path,
                work_dir,
                custom_axes=role_axes["cjk"] or None,
                include_italic=args.include_italic,
            )
        else:
            role_reports["cjk"] = {"mode": "keep-upstream"}

        if lat_follow == "follow-cjk":
            if cjk_layer_spec is not None and (
                (cjk_layer_spec.get("kind") == "vf" and role_axes["latin"] != role_axes["cjk"])
                or lat_scale_eff != 1.0
                or abs(lat_y_eff) > 1e-6
            ):
                lat_layer_spec = {
                    **cjk_layer_spec,
                    "custom_axes": dict(role_axes["latin"]),
                    "scale": lat_scale_eff,
                    "y_offset_pct": lat_y_eff,
                }
            else:
                lat_layer_spec = cjk_layer_spec
            role_reports["latin"] = {"mode": "follow-cjk", **({"custom_axes": dict(role_axes["latin"])} if role_axes["latin"] != role_axes["cjk"] and role_axes["latin"] else {})}
        elif lat_path is not None:
            lat_layer_spec, role_reports["latin"] = resolve_role_layer(
                "latin",
                lat_path,
                work_dir,
                custom_axes=role_axes["latin"] or None,
                include_italic=args.include_italic,
            )
            lat_layer_spec = {
                **lat_layer_spec,
                "scale": lat_scale_eff,
                "y_offset_pct": lat_y_eff,
            }
        else:
            role_reports["latin"] = {"mode": "keep-upstream"}

        if dig_follow == "follow-latin":
            if lat_layer_spec is not None and (
                (lat_layer_spec.get("kind") == "vf" and role_axes["digits"] != role_axes["latin"])
                or dig_scale_eff != lat_layer_spec.get("scale", 1.0)
                or abs(dig_y_eff - float(lat_layer_spec.get("y_offset_pct", 0.0) or 0.0)) > 1e-6
            ):
                dig_layer_spec = {
                    **lat_layer_spec,
                    "custom_axes": dict(role_axes["digits"]),
                    "scale": dig_scale_eff,
                    "y_offset_pct": dig_y_eff,
                }
            else:
                dig_layer_spec = lat_layer_spec
            role_reports["digits"] = {"mode": "follow-latin", **({"custom_axes": dict(role_axes["digits"])} if role_axes["digits"] != role_axes["latin"] and role_axes["digits"] else {})}
        elif dig_follow == "follow-cjk":
            if cjk_layer_spec is not None and (
                (cjk_layer_spec.get("kind") == "vf" and role_axes["digits"] != role_axes["cjk"])
                or dig_scale_eff != 1.0
                or abs(dig_y_eff) > 1e-6
            ):
                dig_layer_spec = {
                    **cjk_layer_spec,
                    "custom_axes": dict(role_axes["digits"]),
                    "scale": dig_scale_eff,
                    "y_offset_pct": dig_y_eff,
                }
            else:
                dig_layer_spec = cjk_layer_spec
            role_reports["digits"] = {"mode": "follow-cjk", **({"custom_axes": dict(role_axes["digits"])} if role_axes["digits"] != role_axes["cjk"] and role_axes["digits"] else {})}
        elif dig_path is not None:
            dig_layer_spec, role_reports["digits"] = resolve_role_layer(
                "digits",
                dig_path,
                work_dir,
                custom_axes=role_axes["digits"] or None,
                include_italic=args.include_italic,
            )
            dig_layer_spec = {
                **dig_layer_spec,
                "scale": dig_scale_eff,
                "y_offset_pct": dig_y_eff,
            }
        else:
            role_reports["digits"] = {"mode": "keep-upstream"}

        built_layers, font_report = build_layered_fonts(
            out_dir=built_fonts_dir,
            cjk_layer=cjk_layer_spec,
            latin_layer=lat_layer_spec,
            digits_layer=dig_layer_spec,
            strip_pua=not args.keep_pua,
            digits_include_punct=args.digits_include_punct,
            align_metrics=args.align_metrics,
        )
        build_mode = str(font_report["mode"])
        lat_scale_applied = 1.0
        dig_scale_applied = 1.0
        lat_y_applied = 0.0
        dig_y_applied = 0.0
        for lrep in font_report.get("layers", []):
            role = str(lrep["role"])
            if lrep.get("custom_axes_applied"):
                applied_axes_by_role[role] = dict(lrep["custom_axes_applied"])
            ma = lrep.get("metrics_adjust") or {}
            if role == "latin":
                lat_scale_applied = float(ma.get("scale", 1.0))
                lat_y_applied = float(ma.get("y_offset_pct", 0.0))
            elif role == "digits":
                dig_scale_applied = float(ma.get("scale", 1.0))
                dig_y_applied = float(ma.get("y_offset_pct", 0.0))
        if dig_follow == "follow-latin" and not any(str(r["role"]) == "digits" for r in font_report.get("layers", [])):
            dig_scale_applied = lat_scale_applied
            dig_y_applied = lat_y_applied
        metrics_report.update(
            {
                "align_metrics_applied": bool(font_report.get("align_metrics")),
                "latin_scale_applied": lat_scale_applied,
                "digits_scale_applied": dig_scale_applied,
                "latin_y_offset_applied": lat_y_applied,
                "digits_y_offset_applied": dig_y_applied,
            }
        )
        metrics_summary = format_metrics_summary(
            latin_scale=lat_scale_applied,
            digits_scale=dig_scale_applied,
            latin_y_offset=lat_y_applied,
            digits_y_offset=dig_y_applied,
        )
        axes_summary = format_applied_axes_summary(applied_axes_by_role)

        if args.cjk_fallback and args.cjk_fallback.strip().lower() not in {"", "keep", "none"}:
            fb_input, fb_vf = resolve_font_source_path(
                "cjk-fallback",
                args.cjk_fallback,
                presets,
                work_dir,
                resolution_log=preset_resolutions,
                release_cache=release_cache,
            )
            if fb_input is None:
                raise ValueError(f"Invalid --cjk-fallback source: {args.cjk_fallback}")
            fb_path, fb_meta = resolve_single_weight(
                "cjk-fallback", fb_input, work_dir, target_weight=400, prefer_vf=fb_vf
            )
            fallback_font_path = built_fonts_dir / "CustomCJK-Fallback.ttf"
            primary_layer = next(
                (layer for layer in built_layers if layer.get("role") == "cjk"),
                built_layers[0],
            )
            if primary_layer.get("kind", "vf") == "static":
                primary_weight_fonts = dict(primary_layer["weight_paths"])
                primary_resolved = {Path(p).resolve() for p in primary_weight_fonts.values()}
            else:
                primary_weight_fonts = {400: Path(primary_layer["path"])}
                primary_resolved = {Path(primary_layer["path"]).resolve()}

            extra_paths: List[Path] = []
            seen_extra: set[Path] = set()
            for layer in built_layers:
                cand_list = (
                    [Path(layer["path"])]
                    if layer.get("kind", "vf") == "vf"
                    else [Path(f["path"]) for f in layer.get("files", [])]
                )
                for cand in cand_list:
                    rc = cand.resolve()
                    if rc not in primary_resolved and rc not in seen_extra:
                        seen_extra.add(rc)
                        extra_paths.append(cand)

            cjk_fallback_report = build_cjk_fallback_font(
                fallback_path=fb_path,
                main_weight_fonts=primary_weight_fonts,
                out_path=fallback_font_path,
                strip_pua=not args.keep_pua,
                extra_covered_fonts=extra_paths,
            )
            cjk_fallback_report["resolved_mode"] = fb_meta.get("mode")
            if not cjk_fallback_report.get("generated"):
                fallback_font_path = None

        mfga_zip, mfga_ver = fetch_or_locate_mfga_zip(args.mfga_source, work_dir / "mfga_dl")
        cjk_fallback_label = (
            format_source_label(args.cjk_fallback, presets, fb_input)
            if fallback_font_path is not None
            else None
        )
        resolved_module_name = resolve_module_name(
            args.module_name,
            cjk_label=cjk_label,
            cjk_fallback_label=cjk_fallback_label,
            latin_label=latin_label,
            digits_label=digits_label,
        )
        resolved_module_description = build_module_description(
            build_mode=build_mode,
            cjk_label=cjk_label,
            cjk_fallback_label=cjk_fallback_label,
            latin_label=latin_label,
            digits_label=digits_label,
            mfga_version=mfga_ver,
            custom_description=args.module_description,
            axes_summary=axes_summary,
            metrics_summary=metrics_summary,
            mono_label=mono_label,
        )
        out_zip_name = build_output_zip_name(resolved_module_name)
        out_zip_path = output_dir / out_zip_name
        pack_report = inject_layered_fonts_and_pack(
            mfga_zip=mfga_zip,
            layers=built_layers,
            output_zip=out_zip_path,
            work_dir=work_dir,
            module_name=resolved_module_name,
            keep_update_json=args.keep_update_json,
            fallback_font=fallback_font_path,
            fallback_filename=fallback_font_path.name if fallback_font_path is not None else "CustomCJK-Fallback.ttf",
            replace_cjk=cjk_layer_spec is not None,
            module_description=resolved_module_description,
            mono_layer=mono_built_layer,
        )
    else:
        build_mode = "static-weights"
        cjk_weights = None
        latin_weights = None
        digits_weights = None

        if cjk_path is not None:
            cjk_weights, role_reports["cjk"] = resolve_role_weights(
                "cjk",
                cjk_path,
                work_dir,
                prefer_vf=args.prefer_vf or cjk_vf_hint,
                custom_axes=role_axes["cjk"] or None,
            )
            if role_reports["cjk"].get("custom_axes_applied"):
                applied_axes_by_role["cjk"] = dict(role_reports["cjk"]["custom_axes_applied"])
        else:
            role_reports["cjk"] = {"mode": "keep-upstream"}

        if lat_follow == "follow-cjk" and role_axes["latin"] == role_axes["cjk"]:
            latin_weights = cjk_weights
            role_reports["latin"] = {"mode": "follow-cjk"}
        elif lat_path is not None:
            latin_weights, role_reports["latin"] = resolve_role_weights(
                "latin",
                lat_path,
                work_dir,
                prefer_vf=args.prefer_vf or lat_vf_hint,
                custom_axes=role_axes["latin"] or None,
            )
            if role_reports["latin"].get("custom_axes_applied"):
                applied_axes_by_role["latin"] = dict(role_reports["latin"]["custom_axes_applied"])
        else:
            role_reports["latin"] = {"mode": "keep-upstream"}

        if dig_follow == "follow-latin" and role_axes["digits"] == role_axes["latin"]:
            digits_weights = latin_weights
            role_reports["digits"] = {"mode": "follow-latin"}
        elif dig_follow == "follow-cjk" and role_axes["digits"] == role_axes["cjk"]:
            digits_weights = cjk_weights
            role_reports["digits"] = {"mode": "follow-cjk"}
        elif dig_path is not None:
            digits_weights, role_reports["digits"] = resolve_role_weights(
                "digits",
                dig_path,
                work_dir,
                prefer_vf=args.prefer_vf or dig_vf_hint,
                custom_axes=role_axes["digits"] or None,
            )
            if role_reports["digits"].get("custom_axes_applied"):
                applied_axes_by_role["digits"] = dict(role_reports["digits"]["custom_axes_applied"])
        else:
            role_reports["digits"] = {"mode": "keep-upstream"}

        axes_summary = format_applied_axes_summary(applied_axes_by_role)

        if lat_scale_eff == "auto":
            lat_scale_num = (
                compute_auto_scale_factor(cjk_weights[400], latin_weights[400])
                if cjk_weights and latin_weights
                else None
            ) or 1.0
        else:
            lat_scale_num = float(lat_scale_eff)
        if dig_scale_eff == "auto":
            if dig_follow == "follow-latin" and dig_scale_spec is None:
                dig_scale_num = lat_scale_num
            else:
                dig_scale_num = (
                    compute_auto_scale_factor(cjk_weights[400], digits_weights[400])
                    if cjk_weights and digits_weights
                    else None
                ) or 1.0
        else:
            dig_scale_num = float(dig_scale_eff)

        metrics_report.update(
            {
                "align_metrics_applied": False,
                "latin_scale_applied": lat_scale_num,
                "digits_scale_applied": dig_scale_num,
                "latin_y_offset_applied": lat_y_eff,
                "digits_y_offset_applied": dig_y_eff,
            }
        )
        metrics_summary = format_metrics_summary(
            latin_scale=lat_scale_num,
            digits_scale=dig_scale_num,
            latin_y_offset=lat_y_eff,
            digits_y_offset=dig_y_eff,
        )

        # 2. Build 100.ttf..900.ttf
        font_report = build_weight_fonts(
            out_dir=built_fonts_dir,
            work_dir=work_dir,
            cjk_weights=cjk_weights,
            latin_weights=latin_weights,
            digits_weights=digits_weights,
            strip_pua=not args.keep_pua,
            digits_include_punct=args.digits_include_punct,
            latin_scale=lat_scale_num,
            digits_scale=dig_scale_num,
            latin_y_offset=lat_y_eff,
            digits_y_offset=dig_y_eff,
        )

        # 2b. Optional CJK fallback: only fills codepoints missing from the main weights.
        if args.cjk_fallback and args.cjk_fallback.strip().lower() not in {"", "keep", "none"}:
            fb_input, fb_vf = resolve_font_source_path(
                "cjk-fallback",
                args.cjk_fallback,
                presets,
                work_dir,
                resolution_log=preset_resolutions,
                release_cache=release_cache,
            )
            if fb_input is None:
                raise ValueError(f"Invalid --cjk-fallback source: {args.cjk_fallback}")
            fb_path, fb_meta = resolve_single_weight(
                "cjk-fallback", fb_input, work_dir, target_weight=400, prefer_vf=fb_vf
            )
            fallback_font_path = built_fonts_dir / "CustomCJK-Fallback.ttf"
            cjk_fallback_report = build_cjk_fallback_font(
                fallback_path=fb_path,
                main_weight_fonts={w: built_fonts_dir / f"{w}.ttf" for w in TARGET_WEIGHTS},
                out_path=fallback_font_path,
                strip_pua=not args.keep_pua,
            )
            cjk_fallback_report["resolved_mode"] = fb_meta.get("mode")
            if not cjk_fallback_report.get("generated"):
                fallback_font_path = None

        # 3. Fetch MFGA base zip and package
        mfga_zip, mfga_ver = fetch_or_locate_mfga_zip(args.mfga_source, work_dir / "mfga_dl")
        cjk_fallback_label = (
            format_source_label(args.cjk_fallback, presets, fb_input)
            if fallback_font_path is not None
            else None
        )
        resolved_module_name = resolve_module_name(
            args.module_name,
            cjk_label=cjk_label,
            cjk_fallback_label=cjk_fallback_label,
            latin_label=latin_label,
            digits_label=digits_label,
        )
        resolved_module_description = build_module_description(
            build_mode=build_mode,
            cjk_label=cjk_label,
            cjk_fallback_label=cjk_fallback_label,
            latin_label=latin_label,
            digits_label=digits_label,
            mfga_version=mfga_ver,
            custom_description=args.module_description,
            axes_summary=axes_summary,
            metrics_summary=metrics_summary,
            mono_label=mono_label,
        )
        out_zip_name = build_output_zip_name(resolved_module_name)
        out_zip_path = output_dir / out_zip_name

        pack_report = inject_fonts_and_pack(
            mfga_zip=mfga_zip,
            built_fonts_dir=built_fonts_dir,
            output_zip=out_zip_path,
            work_dir=work_dir,
            module_name=resolved_module_name,
            keep_update_json=args.keep_update_json,
            fallback_font=fallback_font_path,
            fallback_filename=fallback_font_path.name if fallback_font_path is not None else "CustomCJK-Fallback.ttf",
            module_description=resolved_module_description,
            mono_layer=mono_built_layer,
        )

    if args.no_preview:
        preview_report: Dict[str, object] = {"generated": False, "reason": "disabled"}
    else:
        preview_path = output_dir / "preview.png"
        extra_preview_fallbacks: List[Path] = []
        if cjk_path is None:
            upstream_cjk = _extract_upstream_cjk_preview_font(
                mfga_zip, work_dir / "preview_upstream_cjk.ttf"
            )
            if upstream_cjk is not None:
                extra_preview_fallbacks.append(upstream_cjk)
        try:
            preview_report = generate_preview_image(
                preview_path,
                mode=build_mode,
                module_name=resolved_module_name,
                inputs_summary={
                    "cjk": args.cjk,
                    "latin": args.latin,
                    "digits": args.digits,
                    "mono": mono_label or "keep",
                    "cjk_fallback": args.cjk_fallback or "none",
                    "vf_axes": axes_summary or "",
                    "metrics": metrics_summary or "",
                },
                vf_layers=built_layers if use_layered else None,
                static_weight_fonts=(
                    None
                    if use_layered
                    else {w: built_fonts_dir / f"{w}.ttf" for w in TARGET_WEIGHTS}
                ),
                fallback_font=fallback_font_path,
                extra_fallback_fonts=extra_preview_fallbacks,
                mono_layer=mono_built_layer,
            )
        except Exception as exc:
            logger.warning("Preview image generation failed (%s); continuing.", exc)
            preview_report = {"generated": False, "error": str(exc)}

    full_report = {
        "mode": build_mode,
        "resolved_module_name": resolved_module_name,
        "resolved_module_description": resolved_module_description,
        "inputs": {
            "mfga_source": args.mfga_source,
            "cjk": args.cjk,
            "latin": args.latin,
            "digits": args.digits,
            "cjk_fallback": args.cjk_fallback,
            "module_name": args.module_name,
            "output_vf": args.output_vf,
            "vf_axes": args.vf_axes,
            "cjk_axes": args.cjk_axes,
            "latin_axes": args.latin_axes,
            "digits_axes": args.digits_axes,
            "mono": args.mono,
            "mono_axes": args.mono_axes,
            "include_italic": args.include_italic,
            "align_metrics": args.align_metrics,
            "metrics_adjust": args.metrics_adjust,
        },
        "vf_axes_applied": applied_axes_by_role,
        "metrics": metrics_report,
        "monospace": mono_report,
        "roles": role_reports,
        "preset_resolutions": preset_resolutions,
        "font_build": font_report,
        "cjk_fallback": cjk_fallback_report,
        "package": pack_report,
        "preview": preview_report,
    }
    report_path = output_dir / "build-report.json"
    report_path.write_text(
        json.dumps(full_report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    logger.info("Build complete: %s", out_zip_path)
    logger.info("Build report:   %s", report_path)
    if preview_report.get("generated"):
        logger.info("Preview image:  %s", preview_report["path"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
