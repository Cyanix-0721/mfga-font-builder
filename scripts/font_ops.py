#!/usr/bin/env python3
"""Font weight discovery, VF instantiation, PUA stripping, and CJK/Latin/Digits merging."""

from __future__ import annotations

import logging
import os
import re
import shutil
import zipfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from fontTools.merge import Merger, Options as MergeOptions
from fontTools.subset import Options as SubsetOptions
from fontTools.subset import Subsetter
from fontTools.ttLib import TTFont
from fontTools.ttLib.scaleUpem import scale_upem
from fontTools.varLib.instancer import instantiateVariableFont

logger = logging.getLogger("mfga.font_ops")
logging.getLogger("fontTools.subset").setLevel(logging.WARNING)
logging.getLogger("fontTools.merge").setLevel(logging.WARNING)
logging.getLogger("fontTools.ttLib").setLevel(logging.WARNING)

TARGET_WEIGHTS: Tuple[int, ...] = (100, 200, 300, 400, 500, 600, 700, 800, 900)

PUA_RANGES: Tuple[Tuple[int, int], ...] = (
    (0xE000, 0xF8FF),
    (0xF0000, 0xFFFFD),
    (0x100000, 0x10FFFD),
)

DIGITS_BASE_CODEPOINTS: Set[int] = set(range(0x0030, 0x003A))  # 0-9
DIGITS_PUNCT_CODEPOINTS: Set[int] = {
    0x002B,  # +
    0x002C,  # ,
    0x002D,  # -
    0x002E,  # .
    0x002F,  # /
    0x003A,  # :
    0x0025,  # %
    0x2212,  # −
}

# Standard Latin + common general punctuation covered when Latin is separated from CJK
LATIN_RANGES: Tuple[Tuple[int, int], ...] = (
    (0x0020, 0x007E),  # Basic Latin
    (0x00A0, 0x00FF),  # Latin-1 Supplement
    (0x0100, 0x017F),  # Latin Extended-A
    (0x0180, 0x024F),  # Latin Extended-B
    (0x1E00, 0x1EFF),  # Latin Extended Additional
    (0x2000, 0x206F),  # General Punctuation
    (0x20A0, 0x20CF),  # Currency Symbols
)

# Filename keyword patterns -> approximate CSS/OS2 weight
WEIGHT_PATTERNS: Tuple[Tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"(?:^|[^a-z0-9])(100|thin|hairline)(?:[^a-z0-9]|$)", re.I), 100),
    (re.compile(r"(?:^|[^a-z0-9])(200|extralight|ultralight|xlight)(?:[^a-z0-9]|$)", re.I), 200),
    (re.compile(r"(?:^|[^a-z0-9])(300|light)(?:[^a-z0-9]|$)", re.I), 300),
    (re.compile(r"(?:^|[^a-z0-9])(350|normal|book)(?:[^a-z0-9]|$)", re.I), 350),
    (re.compile(r"(?:^|[^a-z0-9])(400|regular|roman)(?:[^a-z0-9]|$)", re.I), 400),
    (re.compile(r"(?:^|[^a-z0-9])(500|medium)(?:[^a-z0-9]|$)", re.I), 500),
    (re.compile(r"(?:^|[^a-z0-9])(550|demibold|demi)(?:[^a-z0-9]|$)", re.I), 550),
    (re.compile(r"(?:^|[^a-z0-9])(600|semibold)(?:[^a-z0-9]|$)", re.I), 600),
    (re.compile(r"(?:^|[^a-z0-9])(700|bold)(?:[^a-z0-9]|$)", re.I), 700),
    (re.compile(r"(?:^|[^a-z0-9])(800|extrabold|ultrabold|xbold)(?:[^a-z0-9]|$)", re.I), 800),
    (re.compile(r"(?:^|[^a-z0-9])(900|heavy|black)(?:[^a-z0-9]|$)", re.I), 900),
)

ITALIC_PATTERN = re.compile(r"(?:italic|oblique|slant)", re.I)


def expand_ranges(ranges: Iterable[Tuple[int, int]]) -> Set[int]:
    out: Set[int] = set()
    for lo, hi in ranges:
        out.update(range(lo, hi + 1))
    return out


def is_pua(codepoint: int) -> bool:
    return any(lo <= codepoint <= hi for lo, hi in PUA_RANGES)


def is_variable_font(path: Path) -> bool:
    try:
        with TTFont(str(path), lazy=True) as font:
            if "fvar" not in font:
                return False
            return any(axis.axisTag == "wght" for axis in font["fvar"].axes)
    except Exception:
        return False


def get_wght_axis_bounds(path: Path) -> Tuple[float, float]:
    with TTFont(str(path), lazy=True) as font:
        for axis in font["fvar"].axes:
            if axis.axisTag == "wght":
                return float(axis.minValue), float(axis.maxValue)
    return 100.0, 900.0


def detect_font_weight(path: Path) -> Optional[int]:
    """Detect weight from filename first, falling back to OS/2 usWeightClass."""
    stem = path.stem
    for pattern, weight in WEIGHT_PATTERNS:
        if pattern.search(stem):
            return weight
    try:
        with TTFont(str(path), lazy=True) as font:
            if "OS/2" in font:
                return int(font["OS/2"].usWeightClass)
    except Exception:
        pass
    return None


def collect_font_files(input_path: Path, extract_dir: Path) -> List[Path]:
    """Collect .ttf/.otf font files from a file, directory, or zip archive."""
    if input_path.is_file():
        suffix = input_path.suffix.lower()
        if suffix == ".zip":
            extract_dir.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(input_path, "r") as zf:
                zf.extractall(extract_dir)
            search_root = extract_dir
        elif suffix in {".ttf", ".otf"}:
            return [input_path]
        else:
            raise ValueError(f"Unsupported font file format: {input_path}")
    elif input_path.is_dir():
        search_root = input_path
        # Also extract any zip archives dropped inside the local folder
        for zpath in sorted(search_root.glob("*.zip")):
            sub = extract_dir / zpath.stem
            sub.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(zpath, "r") as zf:
                zf.extractall(sub)
        candidates = [
            p
            for root in (search_root, extract_dir)
            if root.exists()
            for p in root.rglob("*")
            if p.is_file()
            and p.suffix.lower() in {".ttf", ".otf"}
            and "__MACOSX" not in p.parts
            and not p.name.startswith("._")
        ]
        if candidates:
            return sorted(candidates)
        raise FileNotFoundError(f"No .ttf/.otf files found in {input_path}")
    else:
        raise FileNotFoundError(f"Font input path does not exist: {input_path}")

    found = sorted(
        p
        for p in search_root.rglob("*")
        if p.is_file()
        and p.suffix.lower() in {".ttf", ".otf"}
        and "__MACOSX" not in p.parts
        and not p.name.startswith("._")
    )
    if not found:
        raise FileNotFoundError(f"No .ttf/.otf files found in {input_path}")
    return found


def pick_best_static_mapping(static_fonts: Sequence[Path]) -> Dict[int, Path]:
    """Map discovered static font files onto TARGET_WEIGHTS (100..900)."""
    # Prefer upright fonts over italics, and TTF over OTF when weights tie
    upright = [p for p in static_fonts if not ITALIC_PATTERN.search(p.stem)]
    pool = upright if upright else list(static_fonts)

    weighted: List[Tuple[int, int, Path]] = []
    for p in pool:
        w = detect_font_weight(p)
        if w is None:
            w = 400
        # Priority: .ttf (0) before .otf (1)
        ext_prio = 0 if p.suffix.lower() == ".ttf" else 1
        weighted.append((w, ext_prio, p))

    # Deduplicate by detected weight (keeping highest priority, e.g., Regular over Normal)
    by_weight: Dict[int, Path] = {}
    for w, _prio, p in sorted(weighted, key=lambda x: (x[0], x[1], len(x[2].name))):
        if w not in by_weight:
            by_weight[w] = p

    if not by_weight:
        raise ValueError("Could not map any static font weights.")

    available = sorted(by_weight.keys())
    mapping: Dict[int, Path] = {}
    for target in TARGET_WEIGHTS:
        if target in by_weight:
            mapping[target] = by_weight[target]
            continue
        # Pick nearest available weight (prefer slightly lighter on tie, e.g. 800 -> 700 Bold)
        nearest = min(available, key=lambda cand: (abs(cand - target), cand > target))
        mapping[target] = by_weight[nearest]
    return mapping


def instantiate_vf_weights(vf_path: Path, out_dir: Path) -> Dict[int, Path]:
    """Instantiate a variable font with a wght axis into static 100..900 .ttf files."""
    out_dir.mkdir(parents=True, exist_ok=True)
    min_w, max_w = get_wght_axis_bounds(vf_path)
    logger.info(
        "Instantiating variable font %s (wght bounds: %.1f..%.1f)",
        vf_path.name,
        min_w,
        max_w,
    )
    with TTFont(str(vf_path), lazy=True) as vf_probe:
        pin_axes = {
            axis.axisTag: float(axis.defaultValue)
            for axis in vf_probe["fvar"].axes
            if axis.axisTag != "wght"
        }
    if pin_axes:
        logger.info(
            "Pinning non-wght axes to defaults for static output: %s",
            {k: v for k, v in pin_axes.items()},
        )
    mapping: Dict[int, Path] = {}
    instantiated_by_value: Dict[float, Path] = {}
    for target in TARGET_WEIGHTS:
        clamped = max(min_w, min(max_w, float(target)))
        if clamped in instantiated_by_value:
            # Axis range narrower than 100..900 (e.g. Google Sans wght 400..700):
            # targets clamped to the same value share one instantiation.
            mapping[target] = instantiated_by_value[clamped]
            continue
        out_path = out_dir / f"{target}.ttf"
        logger.info("Instantiating %s at wght=%s (target %s)", vf_path.name, clamped, target)
        with TTFont(str(vf_path)) as vf:
            inst = instantiateVariableFont(
                vf, {**pin_axes, "wght": clamped}, inplace=False
            )
            if "OS/2" in inst:
                inst["OS/2"].usWeightClass = target
            inst.save(str(out_path))
        mapping[target] = out_path
        instantiated_by_value[clamped] = out_path
    return mapping


def resolve_role_weights(
    role_name: str,
    input_path: Path,
    work_dir: Path,
    prefer_vf: bool = False,
) -> Tuple[Dict[int, Path], Dict[str, object]]:
    """Resolve an input font path/dir/zip into a 100..900 weight->Path dictionary."""
    extract_dir = work_dir / f"extract_{role_name}"
    files = collect_font_files(input_path, extract_dir)

    vf_files = [
        p for p in files if not ITALIC_PATTERN.search(p.stem) and is_variable_font(p)
    ]
    static_files = [p for p in files if p not in vf_files]

    use_vf = bool(vf_files) and (prefer_vf or len(static_files) <= 1)
    if use_vf:
        # Prefer TTF variable font
        vf_chosen = sorted(
            vf_files, key=lambda p: (0 if p.suffix.lower() == ".ttf" else 1, len(p.name))
        )[0]
        inst_dir = work_dir / f"vf_{role_name}"
        mapping = instantiate_vf_weights(vf_chosen, inst_dir)
        meta = {
            "mode": "variable-instantiated",
            "source_file": vf_chosen.name,
            "weights": {str(k): v.name for k, v in mapping.items()},
        }
        return mapping, meta

    if not static_files:
        # Fallback if only italic VF existed
        vf_chosen = vf_files[0]
        mapping = instantiate_vf_weights(vf_chosen, work_dir / f"vf_{role_name}")
        meta = {
            "mode": "variable-instantiated",
            "source_file": vf_chosen.name,
            "weights": {str(k): v.name for k, v in mapping.items()},
        }
        return mapping, meta

    mapping = pick_best_static_mapping(static_files)
    meta = {
        "mode": "static-mapped",
        "weights": {str(k): v.name for k, v in mapping.items()},
    }
    return mapping, meta


def strip_pua_from_font(font: TTFont) -> int:
    """Remove Private Use Area codepoints from all cmap subtables in-place."""
    removed = 0
    if "cmap" not in font:
        return 0
    for table in font["cmap"].tables:
        if not hasattr(table, "cmap") or not table.cmap:
            continue
        to_remove = [cp for cp in table.cmap if is_pua(cp)]
        for cp in to_remove:
            del table.cmap[cp]
            removed += 1
    return removed


def subset_font_to_codepoints(
    src_path: Path,
    dst_path: Path,
    keep_codepoints: Optional[Set[int]] = None,
    exclude_codepoints: Optional[Set[int]] = None,
    target_upem: Optional[int] = None,
    weight_class: Optional[int] = None,
) -> Path:
    """Subset a font to a specific codepoint set and optionally normalize UPM."""
    with TTFont(str(src_path)) as font:
        best_cmap = font.getBestCmap() or {}
        all_cps = set(best_cmap.keys())
        if keep_codepoints is not None:
            final_cps = all_cps & keep_codepoints
        else:
            final_cps = set(all_cps)
        if exclude_codepoints:
            final_cps -= exclude_codepoints

        if not final_cps:
            raise ValueError(
                f"Subsetting {src_path.name} resulted in 0 glyphs; check Unicode coverage."
            )

        opts = SubsetOptions()
        opts.layout_features = ["*"]
        opts.glyph_names = True
        opts.notdef_glyph = True
        opts.notdef_outline = True
        opts.recommended_glyphs = True
        opts.name_IDs = ["*"]
        opts.name_legacy = True
        opts.name_languages = ["*"]
        opts.hinting = True

        subsetter = Subsetter(options=opts)
        subsetter.populate(unicodes=final_cps)
        subsetter.subset(font)

        if target_upem is not None and font["head"].unitsPerEm != target_upem:
            scale_upem(font, target_upem)

        if weight_class is not None and "OS/2" in font:
            font["OS/2"].usWeightClass = weight_class

        dst_path.parent.mkdir(parents=True, exist_ok=True)
        font.save(str(dst_path))
    return dst_path


def _check_outline_compatibility(paths: Sequence[Path]) -> None:
    flavors = set()
    for p in paths:
        with TTFont(str(p), lazy=True) as f:
            if "glyf" in f:
                flavors.add("TTF (glyf)")
            elif "CFF " in f or "CFF2" in f:
                flavors.add("OTF (CFF)")
            else:
                flavors.add("unknown")
    if len(flavors) > 1:
        raise ValueError(
            f"Cannot merge mixed outline formats {sorted(flavors)}. "
            "Please provide all .ttf (TrueType) fonts when mixing CJK/Latin/Digits."
        )


def build_cjk_fallback_font(
    fallback_path: Path,
    main_weight_fonts: Dict[int, Path],
    out_path: Path,
    strip_pua: bool = True,
    weight_class: int = 400,
) -> Dict[str, object]:
    """Build a standalone CJK fallback font containing only codepoints missing from the main weights.

    For every target weight (100..900) it computes fallback_cmap - main_cmap; the
    union of those missing sets is then subsetted out of the fallback font with
    the same PUA cleanup and UPM normalization as the main fonts. Main fonts are
    never modified, so their glyphs and OS/2.usWeightClass stay intact.
    """
    pua_set = expand_ranges(PUA_RANGES) if strip_pua else set()

    with TTFont(str(fallback_path), lazy=True) as fb:
        fallback_cmap = set((fb.getBestCmap() or {}).keys())
    fallback_cmap -= pua_set

    per_weight_missing: Dict[str, int] = {}
    union_missing: Set[int] = set()
    for w in TARGET_WEIGHTS:
        main_path = main_weight_fonts.get(w)
        if main_path is None:
            continue
        with TTFont(str(main_path), lazy=True) as main_font:
            main_cmap = set((main_font.getBestCmap() or {}).keys())
        missing = fallback_cmap - main_cmap
        per_weight_missing[str(w)] = len(missing)
        union_missing |= missing

    report: Dict[str, object] = {
        "generated": False,
        "source": fallback_path.name,
        "missing_codepoints": len(union_missing),
        "per_weight_missing": per_weight_missing,
    }
    if not union_missing:
        logger.info("CJK fallback %s adds no missing codepoints; skipped.", fallback_path.name)
        return report

    base_path = main_weight_fonts.get(400) or next(iter(main_weight_fonts.values()))
    with TTFont(str(base_path), lazy=True) as base:
        target_upem = int(base["head"].unitsPerEm)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    subset_font_to_codepoints(
        fallback_path,
        out_path,
        keep_codepoints=union_missing,
        exclude_codepoints=pua_set,
        target_upem=target_upem,
        weight_class=weight_class,
    )
    report.update(
        {
            "generated": True,
            "output": out_path.name,
            "upem": target_upem,
            "weight_class": weight_class,
        }
    )
    logger.info(
        "Built CJK fallback font %s with %d missing codepoints.",
        out_path.name,
        len(union_missing),
    )
    return report


def build_weight_fonts(
    out_dir: Path,
    work_dir: Path,
    cjk_weights: Optional[Dict[int, Path]],
    latin_weights: Optional[Dict[int, Path]],
    digits_weights: Optional[Dict[int, Path]],
    strip_pua: bool = True,
    digits_include_punct: bool = False,
    max_workers: Optional[int] = None,
) -> Dict[str, object]:
    """Produce final 100.ttf..900.ttf files by copying or subset-merging CJK/Latin/Digits."""
    out_dir.mkdir(parents=True, exist_ok=True)

    digits_set = set(DIGITS_BASE_CODEPOINTS)
    if digits_include_punct:
        digits_set |= DIGITS_PUNCT_CODEPOINTS
    latin_set = expand_ranges(LATIN_RANGES) - digits_set
    pua_set = expand_ranges(PUA_RANGES) if strip_pua else set()

    tasks = [
        {
            "w": w,
            "out_dir": out_dir,
            "work_dir": work_dir,
            "cjk_p": cjk_weights[w] if cjk_weights else None,
            "lat_p": latin_weights[w] if latin_weights else None,
            "dig_p": digits_weights[w] if digits_weights else None,
            "strip_pua": strip_pua,
            "digits_set": digits_set,
            "latin_set": latin_set,
            "pua_set": pua_set,
        }
        for w in TARGET_WEIGHTS
    ]

    workers = max_workers or min(4, os.cpu_count() or 1)
    weights_report: Dict[str, object] = {}
    if workers > 1:
        logger.info("Building %d weight fonts in parallel with %d workers", len(tasks), workers)
        with ProcessPoolExecutor(max_workers=workers) as pool:
            for w, info in pool.map(_build_single_weight, tasks):
                weights_report[str(w)] = info
                logger.info("Finished weight %s (%s)", w, info.get("strategy"))
    else:
        for task in tasks:
            w, info = _build_single_weight(task)
            weights_report[str(w)] = info
            logger.info("Finished weight %s (%s)", w, info.get("strategy"))

    return {
        "strip_pua": strip_pua,
        "digits_include_punct": digits_include_punct,
        "max_workers": workers,
        "weights": {str(w): weights_report[str(w)] for w in TARGET_WEIGHTS},
    }


def _build_single_weight(task: Dict[str, object]) -> Tuple[int, Dict[str, object]]:
    """Build one target weight font (100..900); safe to run in a worker process."""
    w = int(task["w"])
    out_dir = Path(task["out_dir"])
    work_dir = Path(task["work_dir"])
    cjk_p = task["cjk_p"]
    lat_p = task["lat_p"]
    dig_p = task["dig_p"]
    strip_pua = bool(task["strip_pua"])
    pua_set = set(task["pua_set"])
    digits_set = set(task["digits_set"])
    latin_set = set(task["latin_set"])

    logger.info("Building weight %d (cjk=%s, latin=%s, digits=%s)",
                w,
                cjk_p.name if cjk_p else "keep",
                lat_p.name if lat_p else "keep",
                dig_p.name if dig_p else "keep")
    final_path = out_dir / f"{w}.ttf"
    tmp_dir = work_dir / f"merge_{w}"
    tmp_dir.mkdir(parents=True, exist_ok=True)

    # Case 1: Single unified source (e.g. CJK == Latin == Digits, or only one role supplied)
    distinct_sources = {p.resolve() for p in (cjk_p, lat_p, dig_p) if p is not None}
    if len(distinct_sources) == 1:
        src = next(p for p in (cjk_p, lat_p, dig_p) if p is not None)
        if cjk_p is None:
            # Latin-only / Digits-only mode (CJK=keep): restrict to Latin+Digits so MFGA handles CJK
            keep = set()
            if lat_p is not None:
                keep |= latin_set | digits_set
            elif dig_p is not None:
                keep |= digits_set
            subset_font_to_codepoints(
                src,
                final_path,
                keep_codepoints=keep,
                exclude_codepoints=pua_set,
                weight_class=w,
            )
            return w, {
                "strategy": "single-subset",
                "source": src.name,
            }
        # Full font replacement (e.g. MiSans for CJK+Latin+Digits)
        with TTFont(str(src)) as font:
            pua_removed = strip_pua_from_font(font) if strip_pua else 0
            if "OS/2" in font:
                font["OS/2"].usWeightClass = w
            font.save(str(final_path))
        return w, {
            "strategy": "direct-copy",
            "source": src.name,
            "pua_mappings_removed": pua_removed,
        }

    # Case 2: Multi-source mix -> subset non-overlapping ranges + normalize UPM + merge
    merge_inputs: List[Path] = []
    raw_sources = [p for p in (cjk_p, lat_p, dig_p) if p is not None]
    _check_outline_compatibility(raw_sources)

    # Choose base UPM from CJK font if present, else Latin font
    base_for_upem = cjk_p or lat_p or dig_p
    with TTFont(str(base_for_upem), lazy=True) as bf:
        target_upem = int(bf["head"].unitsPerEm)

    if dig_p is not None and (lat_p is None or dig_p.resolve() != lat_p.resolve()):
        dig_sub = tmp_dir / "digits.ttf"
        subset_font_to_codepoints(
            dig_p,
            dig_sub,
            keep_codepoints=digits_set,
            exclude_codepoints=pua_set,
            target_upem=target_upem,
            weight_class=w,
        )
        merge_inputs.append(dig_sub)

    if lat_p is not None and (cjk_p is None or lat_p.resolve() != cjk_p.resolve()):
        lat_keep = set(latin_set)
        if dig_p is None or dig_p.resolve() == lat_p.resolve():
            lat_keep |= digits_set
        lat_sub = tmp_dir / "latin.ttf"
        subset_font_to_codepoints(
            lat_p,
            lat_sub,
            keep_codepoints=lat_keep,
            exclude_codepoints=pua_set,
            target_upem=target_upem,
            weight_class=w,
        )
        merge_inputs.append(lat_sub)

    if cjk_p is not None:
        cjk_exclude = set(pua_set)
        if lat_p is not None and lat_p.resolve() != cjk_p.resolve():
            cjk_exclude |= latin_set
        if dig_p is not None and dig_p.resolve() != cjk_p.resolve():
            cjk_exclude |= digits_set
        cjk_sub = tmp_dir / "cjk.ttf"
        subset_font_to_codepoints(
            cjk_p,
            cjk_sub,
            keep_codepoints=None,
            exclude_codepoints=cjk_exclude,
            target_upem=target_upem,
            weight_class=w,
        )
        merge_inputs.append(cjk_sub)

    if len(merge_inputs) == 1:
        shutil.copy2(merge_inputs[0], final_path)
    else:
        # Put CJK (or base) first so metrics/metadata come from the primary font
        ordered = list(reversed(merge_inputs))
        merge_opts = MergeOptions()
        merge_opts.drop_tables = ["vhea", "vmtx", "VORG", "DSIG"]
        merger = Merger(options=merge_opts)
        merged = merger.merge([str(p) for p in ordered])
        if "OS/2" in merged:
            merged["OS/2"].usWeightClass = w
        merged.save(str(final_path))

    return w, {
        "strategy": "subset-merge",
        "upem": target_upem,
        "cjk": cjk_p.name if cjk_p else "keep",
        "latin": lat_p.name if lat_p else "keep",
        "digits": dig_p.name if dig_p else "keep",
    }
