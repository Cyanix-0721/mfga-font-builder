#!/usr/bin/env python3
"""CLI entrypoint for MFGA Font Builder (local or GitHub Actions CI)."""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from font_ops import (
    TARGET_WEIGHTS,
    build_cjk_fallback_font,
    build_vf_fonts,
    build_weight_fonts,
    find_variable_font,
    resolve_role_weights,
    resolve_single_weight,
)
from font_preview import generate_preview_image
from mfga_pack import (
    download_file,
    fetch_or_locate_mfga_zip,
    inject_fonts_and_pack,
    inject_vf_fonts_and_pack,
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
        help="Output true Variable Font(s) and rewrite fonts.xml when all active sources provide wght VFs.",
    )
    parser.add_argument(
        "--keep-pua",
        action="store_true",
        help="Do not strip Private Use Area (PUA) codepoints from main fonts (default strips PUA).",
    )
    parser.add_argument(
        "--module-name",
        default="MFGA Custom Font",
        help="Custom module display name written to module.prop.",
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

    built_fonts_dir = work_dir / "built_fonts"
    cjk_fallback_report: Dict[str, object] = {}
    fallback_font_path: Optional[Path] = None

    # 2. Try true Variable Font output mode if requested
    use_output_vf = False
    vf_layers = []
    cjk_vf_file = None
    lat_vf_file = None
    dig_vf_file = None
    if args.output_vf:
        cjk_vf_file = find_variable_font("cjk", cjk_path, work_dir) if cjk_path is not None else None
        if lat_follow == "follow-cjk":
            lat_vf_file = cjk_vf_file
        elif lat_path is not None:
            lat_vf_file = find_variable_font("latin", lat_path, work_dir)
        if dig_follow == "follow-latin":
            dig_vf_file = lat_vf_file
        elif dig_follow == "follow-cjk":
            dig_vf_file = cjk_vf_file
        elif dig_path is not None:
            dig_vf_file = find_variable_font("digits", dig_path, work_dir)

        active_ok = (
            (cjk_path is None or cjk_vf_file is not None)
            and (lat_path is None or lat_vf_file is not None)
            and (dig_path is None or dig_vf_file is not None)
        )
        if active_ok:
            use_output_vf = True
        else:
            logger.warning(
                "--output-vf requested, but not all active sources provide a wght Variable Font; "
                "falling back to static 100..900.ttf output."
            )

    if use_output_vf:
        build_mode = "variable-font"
        role_reports["cjk"] = (
            {"mode": "variable-font", "source_file": cjk_vf_file.name}
            if cjk_vf_file is not None
            else {"mode": "keep-upstream"}
        )
        role_reports["latin"] = (
            {"mode": lat_follow}
            if lat_follow
            else (
                {"mode": "variable-font", "source_file": lat_vf_file.name}
                if lat_vf_file is not None
                else {"mode": "keep-upstream"}
            )
        )
        role_reports["digits"] = (
            {"mode": dig_follow}
            if dig_follow
            else (
                {"mode": "variable-font", "source_file": dig_vf_file.name}
                if dig_vf_file is not None
                else {"mode": "keep-upstream"}
            )
        )
        vf_layers, font_report = build_vf_fonts(
            out_dir=built_fonts_dir,
            cjk_vf=cjk_vf_file,
            latin_vf=lat_vf_file,
            digits_vf=dig_vf_file,
            strip_pua=not args.keep_pua,
            digits_include_punct=args.digits_include_punct,
        )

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
            primary_vf_layer = next(
                (layer for layer in vf_layers if layer.get("role") == "cjk"),
                vf_layers[0],
            )
            extra_paths = [
                Path(layer["path"])
                for layer in vf_layers
                if Path(layer["path"]) != Path(primary_vf_layer["path"])
            ]
            cjk_fallback_report = build_cjk_fallback_font(
                fallback_path=fb_path,
                main_weight_fonts={400: Path(primary_vf_layer["path"])},
                out_path=fallback_font_path,
                strip_pua=not args.keep_pua,
                extra_covered_fonts=extra_paths,
            )
            cjk_fallback_report["resolved_mode"] = fb_meta.get("mode")
            if not cjk_fallback_report.get("generated"):
                fallback_font_path = None

        mfga_zip, _ = fetch_or_locate_mfga_zip(args.mfga_source, work_dir / "mfga_dl")
        out_zip_name = build_output_zip_name(args.module_name)
        out_zip_path = output_dir / out_zip_name
        pack_report = inject_vf_fonts_and_pack(
            mfga_zip=mfga_zip,
            vf_layers=vf_layers,
            output_zip=out_zip_path,
            work_dir=work_dir,
            module_name=args.module_name,
            keep_update_json=args.keep_update_json,
            fallback_font=fallback_font_path,
            fallback_filename=fallback_font_path.name if fallback_font_path is not None else "CustomCJK-Fallback.ttf",
            replace_cjk=cjk_vf_file is not None,
        )
    else:
        build_mode = "static-weights"
        cjk_weights = None
        latin_weights = None
        digits_weights = None

        if cjk_path is not None:
            cjk_weights, role_reports["cjk"] = resolve_role_weights(
                "cjk", cjk_path, work_dir, prefer_vf=args.prefer_vf or cjk_vf_hint
            )
        else:
            role_reports["cjk"] = {"mode": "keep-upstream"}

        if lat_follow == "follow-cjk":
            latin_weights = cjk_weights
            role_reports["latin"] = {"mode": "follow-cjk"}
        elif lat_path is not None:
            latin_weights, role_reports["latin"] = resolve_role_weights(
                "latin", lat_path, work_dir, prefer_vf=args.prefer_vf or lat_vf_hint
            )
        else:
            role_reports["latin"] = {"mode": "keep-upstream"}

        if dig_follow == "follow-latin":
            digits_weights = latin_weights
            role_reports["digits"] = {"mode": "follow-latin"}
        elif dig_follow == "follow-cjk":
            digits_weights = cjk_weights
            role_reports["digits"] = {"mode": "follow-cjk"}
        elif dig_path is not None:
            digits_weights, role_reports["digits"] = resolve_role_weights(
                "digits", dig_path, work_dir, prefer_vf=args.prefer_vf or dig_vf_hint
            )
        else:
            role_reports["digits"] = {"mode": "keep-upstream"}

        # 2. Build 100.ttf..900.ttf
        font_report = build_weight_fonts(
            out_dir=built_fonts_dir,
            work_dir=work_dir,
            cjk_weights=cjk_weights,
            latin_weights=latin_weights,
            digits_weights=digits_weights,
            strip_pua=not args.keep_pua,
            digits_include_punct=args.digits_include_punct,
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
        mfga_zip, _ = fetch_or_locate_mfga_zip(args.mfga_source, work_dir / "mfga_dl")
        out_zip_name = build_output_zip_name(args.module_name)
        out_zip_path = output_dir / out_zip_name

        pack_report = inject_fonts_and_pack(
            mfga_zip=mfga_zip,
            built_fonts_dir=built_fonts_dir,
            output_zip=out_zip_path,
            work_dir=work_dir,
            module_name=args.module_name,
            keep_update_json=args.keep_update_json,
            fallback_font=fallback_font_path,
            fallback_filename=fallback_font_path.name if fallback_font_path is not None else "CustomCJK-Fallback.ttf",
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
                module_name=args.module_name,
                inputs_summary={
                    "cjk": args.cjk,
                    "latin": args.latin,
                    "digits": args.digits,
                    "cjk_fallback": args.cjk_fallback or "none",
                },
                vf_layers=vf_layers if use_output_vf else None,
                static_weight_fonts=(
                    None
                    if use_output_vf
                    else {w: built_fonts_dir / f"{w}.ttf" for w in TARGET_WEIGHTS}
                ),
                fallback_font=fallback_font_path,
                extra_fallback_fonts=extra_preview_fallbacks,
            )
        except Exception as exc:
            logger.warning("Preview image generation failed (%s); continuing.", exc)
            preview_report = {"generated": False, "error": str(exc)}

    full_report = {
        "mode": build_mode,
        "inputs": {
            "mfga_source": args.mfga_source,
            "cjk": args.cjk,
            "latin": args.latin,
            "digits": args.digits,
            "cjk_fallback": args.cjk_fallback,
            "module_name": args.module_name,
            "output_vf": args.output_vf,
        },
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
