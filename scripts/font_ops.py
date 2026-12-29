#!/usr/bin/env python3
"""Font weight discovery, VF instantiation, PUA stripping, and CJK/Latin/Digits merging."""

from __future__ import annotations

import logging
import math
import os
import re
import shutil
import zipfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from fontTools.merge import Merger, Options as MergeOptions
from fontTools.misc.transform import Offset
from fontTools.pens.boundsPen import BoundsPen
from fontTools.pens.t2CharStringPen import T2CharStringPen
from fontTools.pens.transformPen import TransformPen
from fontTools.subset import Options as SubsetOptions
from fontTools.subset import Subsetter
from fontTools.ttLib import TTFont, newTable
from fontTools.ttLib.scaleUpem import scale_upem
from fontTools.varLib.instancer import instantiateVariableFont
from fontTools.varLib.models import normalizeValue, piecewiseLinearMap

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

NAMED_WEIGHT_TO_CSS: Dict[str, int] = {
    "thin": 100,
    "hairline": 100,
    "extralight": 200,
    "ultralight": 200,
    "xlight": 200,
    "light": 300,
    "normal": 350,
    "book": 350,
    "regular": 400,
    "roman": 400,
    "medium": 500,
    "demibold": 550,
    "demi": 550,
    "semibold": 600,
    "bold": 700,
    "extrabold": 800,
    "ultrabold": 800,
    "xbold": 800,
    "heavy": 900,
    "black": 900,
}


def _normalize_subfamily_name(name: str) -> str:
    return re.sub(r"[\s_-]+", "", name.strip().lower())


def _extract_named_wght_anchors(font: TTFont) -> Dict[int, float]:
    """Extract strictly increasing {CSS_weight: VF_wght_coord} anchors from fvar instances."""
    if "fvar" not in font or "name" not in font:
        return {}
    anchors: Dict[int, float] = {}
    for inst in font["fvar"].instances:
        raw_name = font["name"].getDebugName(inst.subfamilyNameID) or ""
        if not raw_name or ITALIC_PATTERN.search(raw_name):
            continue
        css_w = NAMED_WEIGHT_TO_CSS.get(_normalize_subfamily_name(raw_name))
        if css_w is None or "wght" not in inst.coordinates:
            continue
        if css_w not in anchors:
            anchors[css_w] = float(inst.coordinates["wght"])
    if len(anchors) < 2:
        return {}
    vals = [anchors[k] for k in sorted(anchors)]
    if any(vals[i] >= vals[i + 1] for i in range(len(vals) - 1)):
        return {}
    return anchors


def _interp_css_to_vf_wght(
    css_w: float,
    anchors: Dict[int, float],
    min_w: float,
    max_w: float,
) -> float:
    """Map CSS target weight (100..900) to a VF wght coordinate using named anchors."""
    if not anchors:
        return max(min_w, min(max_w, float(css_w)))
    keys = sorted(anchors)
    if css_w <= keys[0]:
        return max(min_w, min(max_w, anchors[keys[0]]))
    if css_w >= keys[-1]:
        return max(min_w, min(max_w, anchors[keys[-1]]))
    for i in range(len(keys) - 1):
        k0, k1 = keys[i], keys[i + 1]
        if k0 <= css_w <= k1:
            t = (css_w - k0) / (k1 - k0)
            v = anchors[k0] + t * (anchors[k1] - anchors[k0])
            return max(min_w, min(max_w, v))
    return max(min_w, min(max_w, float(css_w)))


def normalize_vf_wght_axis(font: TTFont) -> Dict[str, object]:
    """Remap a non-standard VF wght axis (e.g. MiSansVF 150..700) to CSS 100..900 via fvar+avar."""
    if "fvar" not in font:
        return {"remapped": False, "reason": "no-fvar"}
    w_axes = [a for a in font["fvar"].axes if a.axisTag == "wght"]
    if not w_axes:
        return {"remapped": False, "reason": "no-wght-axis"}
    w_axis = w_axes[0]
    old_triple = (float(w_axis.minValue), float(w_axis.defaultValue), float(w_axis.maxValue))
    anchors = _extract_named_wght_anchors(font)
    needs_remap = (
        len(anchors) >= 2
        and 400 in anchors
        and abs(anchors[400] - old_triple[1]) <= 1.0
        and any(abs(css_w - old_w) > 10.0 for css_w, old_w in anchors.items())
    )
    if not needs_remap:
        return {
            "remapped": False,
            "min": old_triple[0],
            "default": old_triple[1],
            "max": old_triple[2],
        }

    new_triple = (float(min(anchors)), 400.0, float(max(anchors)))
    old_avar = font["avar"].segments.get("wght") if "avar" in font else None
    seg: Dict[float, float] = {-1.0: -1.0, 0.0: 0.0, 1.0: 1.0}
    for css_w, old_w in sorted(anchors.items()):
        n_new = float(normalizeValue(css_w, new_triple))
        n_old = float(normalizeValue(old_w, old_triple))
        if old_avar:
            n_old = float(piecewiseLinearMap(n_old, old_avar))
        k = -1.0 if abs(n_new + 1.0) < 1e-6 else (1.0 if abs(n_new - 1.0) < 1e-6 else (0.0 if abs(n_new) < 1e-6 else round(n_new, 6)))
        v = -1.0 if abs(n_old + 1.0) < 1e-6 else (1.0 if abs(n_old - 1.0) < 1e-6 else (0.0 if abs(n_old) < 1e-6 else round(n_old, 6)))
        seg[k] = v

    sorted_keys = sorted(seg.keys())
    for i in range(len(sorted_keys) - 1):
        if seg[sorted_keys[i]] > seg[sorted_keys[i + 1]]:
            return {
                "remapped": False,
                "reason": "non-monotonic-avar",
                "min": old_triple[0],
                "default": old_triple[1],
                "max": old_triple[2],
            }

    w_axis.minValue, w_axis.defaultValue, w_axis.maxValue = new_triple

    if "name" in font:
        for inst in font["fvar"].instances:
            raw_name = font["name"].getDebugName(inst.subfamilyNameID) or ""
            if not raw_name or ITALIC_PATTERN.search(raw_name):
                continue
            css_w = NAMED_WEIGHT_TO_CSS.get(_normalize_subfamily_name(raw_name))
            if css_w is not None and "wght" in inst.coordinates:
                inst.coordinates["wght"] = float(css_w)

    if "STAT" in font and "name" in font:
        st = font["STAT"].table
        if (
            getattr(st, "DesignAxisRecord", None)
            and getattr(st, "AxisValueArray", None)
            and getattr(st.AxisValueArray, "AxisValue", None)
        ):
            wght_indices = {
                idx
                for idx, rec in enumerate(st.DesignAxisRecord.Axis)
                if rec.AxisTag == "wght"
            }
            for av in st.AxisValueArray.AxisValue:
                if getattr(av, "AxisIndex", None) not in wght_indices:
                    continue
                raw_name = font["name"].getDebugName(av.ValueNameID) or ""
                if not raw_name or ITALIC_PATTERN.search(raw_name):
                    continue
                css_w = NAMED_WEIGHT_TO_CSS.get(_normalize_subfamily_name(raw_name))
                if css_w is None:
                    continue
                if av.Format in (1, 3):
                    av.Value = float(css_w)
                elif av.Format == 2:
                    av.NominalValue = float(css_w)
                    if av.RangeMinValue > av.NominalValue:
                        av.RangeMinValue = av.NominalValue
                    if av.RangeMaxValue < av.NominalValue:
                        av.RangeMaxValue = av.NominalValue

    if "avar" not in font:
        avar = newTable("avar")
        avar.segments = {}
        font["avar"] = avar
    font["avar"].segments["wght"] = seg

    if "OS/2" in font:
        font["OS/2"].usWeightClass = 400
    if "DSIG" in font:
        del font["DSIG"]

    logger.info(
        "Remapped VF wght axis %s -> %s using %d named anchors",
        old_triple,
        new_triple,
        len(anchors),
    )
    return {
        "remapped": True,
        "old_bounds": list(old_triple),
        "new_bounds": list(new_triple),
        "anchors": {str(k): v for k, v in sorted(anchors.items())},
    }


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


def parse_vf_axes_spec(spec: Optional[str]) -> Dict[str, float]:
    """Parse comma/semicolon-separated TAG=VALUE pairs for non-wght VF axes."""
    if not spec or not spec.strip():
        return {}
    result: Dict[str, float] = {}
    for raw in re.split(r"[,;]+", spec):
        token = raw.strip()
        if not token:
            continue
        if "=" not in token:
            raise ValueError(f"Invalid VF axis token {token!r}; expected TAG=VALUE.")
        tag_raw, val_raw = token.split("=", 1)
        tag = tag_raw.strip()
        if not (1 <= len(tag) <= 4) or not all(33 <= ord(c) <= 126 for c in tag):
            raise ValueError(f"Invalid VF axis tag {tag!r}; expected 1-4 printable ASCII chars.")
        if tag.lower() == "wght":
            raise ValueError(
                "Cannot pin 'wght' axis via custom VF axes; weight is controlled automatically."
            )
        try:
            val = float(val_raw.strip())
        except ValueError as exc:
            raise ValueError(f"Invalid numeric value for VF axis {tag!r}: {val_raw!r}") from exc
        if not math.isfinite(val):
            raise ValueError(f"VF axis value for {tag!r} must be finite: {val_raw!r}")
        result[tag] = val
    return result


def parse_role_vf_axes(
    spec: Optional[str],
) -> Tuple[Dict[str, float], Dict[str, Dict[str, float]]]:
    """Parse global or role-scoped VF axes (e.g. 'ROND=100' or 'latin:ROND=100,opsz=18;digits:ROND=0')."""
    if not spec or not spec.strip():
        return {}, {}
    valid_roles = {"cjk", "latin", "digits", "mono"}
    global_axes: Dict[str, float] = {}
    role_axes: Dict[str, Dict[str, float]] = {}

    for clause in spec.split(";"):
        clause = clause.strip()
        if not clause:
            continue
        current_role: Optional[str] = None
        for token in clause.split(","):
            token = token.strip()
            if not token:
                continue
            if ":" in token:
                role_raw, kv = token.split(":", 1)
                role = role_raw.strip().lower()
                if role not in valid_roles:
                    raise ValueError(
                        f"Unknown role {role_raw!r} in VF axes spec; expected one of {sorted(valid_roles)}."
                    )
                current_role = role
                parsed = parse_vf_axes_spec(kv)
                role_axes.setdefault(role, {}).update(parsed)
            else:
                parsed = parse_vf_axes_spec(token)
                if current_role is not None:
                    role_axes.setdefault(current_role, {}).update(parsed)
                else:
                    global_axes.update(parsed)
    return global_axes, role_axes


def _resolve_vf_pin_axes(
    font: TTFont,
    custom_axes: Optional[Dict[str, float]] = None,
    font_label: str = "",
) -> Tuple[Dict[str, float], Dict[str, float], List[str]]:
    """Build non-wght pinning coordinates with validation, clamping, and unknown-axis warnings."""
    axes_by_tag = {
        axis.axisTag: axis
        for axis in font["fvar"].axes
        if axis.axisTag != "wght"
    }
    pin_axes = {tag: float(axis.defaultValue) for tag, axis in axes_by_tag.items()}
    applied: Dict[str, float] = {}
    ignored: List[str] = []
    label = font_label or "VF"

    for tag, raw_val in (custom_axes or {}).items():
        if tag.lower() == "wght":
            raise ValueError(
                "Cannot pin 'wght' axis via custom VF axes; weight is controlled automatically."
            )
        if tag not in axes_by_tag:
            logger.warning("VF %s does not define axis %r; ignoring.", label, tag)
            ignored.append(tag)
            continue
        axis = axes_by_tag[tag]
        min_v, max_v = float(axis.minValue), float(axis.maxValue)
        val = float(raw_val)
        clamped = max(min_v, min(max_v, val))
        if abs(clamped - val) > 1e-6:
            logger.warning(
                "Clamping VF %s axis %s from %s to valid range [%s, %s] -> %s",
                label,
                tag,
                val,
                min_v,
                max_v,
                clamped,
            )
        pin_axes[tag] = clamped
        applied[tag] = clamped

    return pin_axes, applied, ignored


def instantiate_vf_weights(
    vf_path: Path,
    out_dir: Path,
    custom_axes: Optional[Dict[str, float]] = None,
) -> Dict[int, Path]:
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
        pin_axes, applied, _ignored = _resolve_vf_pin_axes(
            vf_probe, custom_axes=custom_axes, font_label=vf_path.name
        )
        anchors = _extract_named_wght_anchors(vf_probe)
    if pin_axes:
        logger.info(
            "Pinning non-wght axes for static output: %s%s",
            {k: v for k, v in pin_axes.items()},
            f" (custom: {applied})" if applied else "",
        )
    use_anchors = (
        len(anchors) >= 2
        and any(abs(css_w - old_w) > 10.0 for css_w, old_w in anchors.items())
    )
    if use_anchors:
        logger.info("Using named-instance wght anchor mapping: %s", anchors)
    mapping: Dict[int, Path] = {}
    instantiated_by_value: Dict[float, Path] = {}
    for target in TARGET_WEIGHTS:
        if use_anchors:
            clamped = round(_interp_css_to_vf_wght(float(target), anchors, min_w, max_w), 2)
        else:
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
    custom_axes: Optional[Dict[str, float]] = None,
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
        with TTFont(str(vf_chosen), lazy=True) as vf_probe:
            _pins, applied, ignored = _resolve_vf_pin_axes(
                vf_probe, custom_axes=custom_axes, font_label=vf_chosen.name
            )
        mapping = instantiate_vf_weights(vf_chosen, inst_dir, custom_axes=custom_axes)
        meta: Dict[str, object] = {
            "mode": "variable-instantiated",
            "source_file": vf_chosen.name,
            "weights": {str(k): v.name for k, v in mapping.items()},
        }
        if applied:
            meta["custom_axes_applied"] = applied
        if ignored:
            meta["custom_axes_ignored"] = ignored
        return mapping, meta

    if not static_files:
        # Fallback if only italic VF existed
        vf_chosen = vf_files[0]
        with TTFont(str(vf_chosen), lazy=True) as vf_probe:
            _pins, applied, ignored = _resolve_vf_pin_axes(
                vf_probe, custom_axes=custom_axes, font_label=vf_chosen.name
            )
        mapping = instantiate_vf_weights(
            vf_chosen, work_dir / f"vf_{role_name}", custom_axes=custom_axes
        )
        meta = {
            "mode": "variable-instantiated",
            "source_file": vf_chosen.name,
            "weights": {str(k): v.name for k, v in mapping.items()},
        }
        if applied:
            meta["custom_axes_applied"] = applied
        if ignored:
            meta["custom_axes_ignored"] = ignored
        return mapping, meta

    mapping = pick_best_static_mapping(static_files)
    meta = {
        "mode": "static-mapped",
        "weights": {str(k): v.name for k, v in mapping.items()},
    }
    return mapping, meta


def resolve_single_weight(
    role_name: str,
    input_path: Path,
    work_dir: Path,
    target_weight: int = 400,
    prefer_vf: bool = False,
) -> Tuple[Path, Dict[str, object]]:
    """Resolve an input font path/dir/zip into a single target static weight (default 400)."""
    extract_dir = work_dir / f"extract_{role_name}"
    files = collect_font_files(input_path, extract_dir)

    vf_files = [
        p for p in files if not ITALIC_PATTERN.search(p.stem) and is_variable_font(p)
    ]
    static_files = [p for p in files if p not in vf_files]

    use_vf = bool(vf_files) and (prefer_vf or len(static_files) <= 1)
    if use_vf or not static_files:
        vf_chosen = sorted(
            vf_files, key=lambda p: (0 if p.suffix.lower() == ".ttf" else 1, len(p.name))
        )[0]
        inst_dir = work_dir / f"vf_{role_name}"
        inst_dir.mkdir(parents=True, exist_ok=True)
        out_path = inst_dir / f"{target_weight}.ttf"
        min_w, max_w = get_wght_axis_bounds(vf_chosen)
        with TTFont(str(vf_chosen)) as vf:
            pin_axes = {
                axis.axisTag: float(axis.defaultValue)
                for axis in vf["fvar"].axes
                if axis.axisTag != "wght"
            }
            anchors = _extract_named_wght_anchors(vf)
            use_anchors = (
                len(anchors) >= 2
                and any(abs(css_w - old_w) > 10.0 for css_w, old_w in anchors.items())
            )
            clamped = (
                round(_interp_css_to_vf_wght(float(target_weight), anchors, min_w, max_w), 2)
                if use_anchors
                else max(min_w, min(max_w, float(target_weight)))
            )
            logger.info(
                "Instantiating single weight %s from %s at wght=%s (target %s)",
                target_weight,
                vf_chosen.name,
                clamped,
                target_weight,
            )
            inst = instantiateVariableFont(
                vf, {**pin_axes, "wght": clamped}, inplace=False
            )
            if "OS/2" in inst:
                inst["OS/2"].usWeightClass = target_weight
            inst.save(str(out_path))
        return out_path, {
            "mode": "variable-instantiated-single",
            "source_file": vf_chosen.name,
            "weight": target_weight,
            "wght_coord": clamped,
        }

    chosen = pick_best_static_mapping(static_files)[target_weight]
    return chosen, {
        "mode": "static-mapped-single",
        "source_file": chosen.name,
        "weight": target_weight,
    }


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


def parse_scale_value(raw: Optional[str]) -> Optional[object]:
    """Parse a scale spec: empty -> None, 'auto' -> 'auto', or float in [0.5, 2.0]."""
    if raw is None:
        return None
    clean = str(raw).strip().lower()
    if not clean:
        return None
    if clean == "auto":
        return "auto"
    try:
        val = float(clean)
    except ValueError as exc:
        raise ValueError(f"Invalid scale value {raw!r}; expected 'auto' or a number in [0.5, 2.0].") from exc
    if not math.isfinite(val) or not (0.5 <= val <= 2.0):
        raise ValueError(f"Scale value {val} out of allowed range [0.5, 2.0].")
    return val


def parse_y_offset_value(raw: Optional[str]) -> float:
    """Parse a vertical baseline offset (% of em) in [-25, 25]; optional trailing '%'."""
    if raw is None:
        return 0.0
    clean = str(raw).strip()
    if not clean:
        return 0.0
    if clean.endswith("%"):
        clean = clean[:-1].strip()
    try:
        val = float(clean)
    except ValueError as exc:
        raise ValueError(f"Invalid y-offset value {raw!r}; expected a percentage in [-25, 25].") from exc
    if not math.isfinite(val) or not (-25.0 <= val <= 25.0):
        raise ValueError(f"y-offset value {val}% out of allowed range [-25, 25].")
    return val


def parse_metrics_adjust_spec(spec: Optional[str]) -> Dict[str, object]:
    """Parse compact metrics adjustments (e.g. 'latin_scale=0.95,digits_scale=1.02,latin_y=-2')."""
    if not spec or not spec.strip():
        return {}
    key_map = {
        "latin_scale": ("latin_scale", "scale"),
        "digits_scale": ("digits_scale", "scale"),
        "latin_y": ("latin_y_offset", "y"),
        "latin_y_offset": ("latin_y_offset", "y"),
        "digits_y": ("digits_y_offset", "y"),
        "digits_y_offset": ("digits_y_offset", "y"),
    }
    parsed: Dict[str, object] = {}
    for raw in re.split(r"[,;]+", spec):
        token = raw.strip()
        if not token:
            continue
        if "=" not in token:
            raise ValueError(f"Invalid metrics_adjust token {token!r}; expected KEY=VALUE.")
        k_raw, v_raw = token.split("=", 1)
        k_norm = k_raw.strip().lower().replace("-", "_")
        if k_norm not in key_map:
            raise ValueError(
                f"Unknown metrics_adjust key {k_raw!r}; expected one of {sorted(key_map.keys())}."
            )
        canon_key, kind = key_map[k_norm]
        if kind == "scale":
            val = parse_scale_value(v_raw)
            if val is not None:
                parsed[canon_key] = val
        else:
            parsed[canon_key] = parse_y_offset_value(v_raw)
    return parsed


def extract_vertical_metrics_ratios(font_path: Path) -> Dict[str, float]:
    """Extract hhea and OS/2 vertical metric ratios relative to unitsPerEm."""
    with TTFont(str(font_path), lazy=True) as font:
        upem = float(font["head"].unitsPerEm)
        if upem <= 0:
            raise ValueError(f"Invalid unitsPerEm in {font_path}: {upem}")
        ratios: Dict[str, float] = {}
        if "hhea" in font:
            hhea = font["hhea"]
            ratios["hhea_ascent"] = float(hhea.ascent) / upem
            ratios["hhea_descent"] = float(hhea.descent) / upem
            ratios["hhea_lineGap"] = float(hhea.lineGap) / upem
        if "OS/2" in font:
            os2 = font["OS/2"]
            ratios["os2_sTypoAscender"] = float(os2.sTypoAscender) / upem
            ratios["os2_sTypoDescender"] = float(os2.sTypoDescender) / upem
            ratios["os2_sTypoLineGap"] = float(os2.sTypoLineGap) / upem
            ratios["os2_usWinAscent"] = float(os2.usWinAscent) / upem
            ratios["os2_usWinDescent"] = float(os2.usWinDescent) / upem
        return ratios


def measure_cap_height_ratio(font_path: Path) -> Optional[float]:
    """Measure CapHeight / UPM ratio via OS/2.sCapHeight or fallback 'H'/'A' outline bounds."""
    with TTFont(str(font_path), lazy=True) as font:
        upem = float(font["head"].unitsPerEm)
        if upem <= 0:
            return None
        if "OS/2" in font:
            cap = int(getattr(font["OS/2"], "sCapHeight", 0) or 0)
            if cap > 0:
                return float(cap) / upem

    with TTFont(str(font_path)) as font:
        upem = float(font["head"].unitsPerEm)
        cmap = font.getBestCmap() or {}
        glyph_set = font.getGlyphSet()
        for cp in (0x48, 0x41):  # 'H', 'A'
            gname = cmap.get(cp)
            if not gname or gname not in glyph_set:
                continue
            bp = BoundsPen(glyph_set)
            glyph_set[gname].draw(bp)
            if bp.bounds is not None:
                height = float(bp.bounds[3] - bp.bounds[1])
                if height > 0:
                    return height / upem
    return None


def compute_auto_scale_factor(
    reference_cjk_path: Path,
    target_font_path: Path,
    min_scale: float = 0.85,
    max_scale: float = 1.15,
) -> Optional[float]:
    """Compute gentle visual scale factor matching target cap height to reference CJK's cap height."""
    ref_ratio = measure_cap_height_ratio(reference_cjk_path)
    tgt_ratio = measure_cap_height_ratio(target_font_path)
    if not ref_ratio or not tgt_ratio:
        return None
    raw = ref_ratio / tgt_ratio
    clamped = max(min_scale, min(max_scale, raw))
    return round(clamped, 4)


def shift_font_vertical(font: TTFont, y_offset_pct: float) -> int:
    """Vertically shift all glyph outlines by y_offset_pct (% of current em); returns dy in font units."""
    upem = int(font["head"].unitsPerEm)
    dy = int(round(upem * float(y_offset_pct) / 100.0))
    if dy == 0:
        return 0

    if "glyf" in font:
        glyf = font["glyf"]
        glyph_order = font.getGlyphOrder()
        for gname in glyph_order:
            g = glyf[gname]
            if not g.isComposite() and getattr(g, "numberOfContours", 0) > 0:
                g.coordinates.translate((0, dy))
                g.recalcBounds(glyf)
        for gname in glyph_order:
            g = glyf[gname]
            if g.isComposite():
                for comp in g.components:
                    comp.y += dy
                g.recalcBounds(glyf)
        return dy

    if "CFF " in font:
        cff = font["CFF "].cff
        top = cff.topDictIndex[0]
        cs_dict = top.CharStrings
        glyph_set = font.getGlyphSet()
        hmtx = font["hmtx"]
        default_private = getattr(top, "Private", None)
        for gname in font.getGlyphOrder():
            if gname == ".notdef" or gname not in cs_dict:
                continue
            orig_cs = cs_dict[gname]
            private = getattr(orig_cs, "private", None) or default_private
            adv_w = hmtx[gname][0] if gname in hmtx.metrics else 0
            pen = T2CharStringPen(adv_w, None)
            tpen = TransformPen(pen, Offset(0, dy))
            glyph_set[gname].draw(tpen)
            cs_dict[gname] = pen.getCharString(private=private, globalSubrs=cff.GlobalSubrs)
        return dy

    logger.warning("shift_font_vertical: unsupported outline format; skipped.")
    return 0


def apply_vertical_metrics_ratios(font: TTFont, ratios: Dict[str, float]) -> Dict[str, int]:
    """Apply reference vertical metric ratios relative to current head.unitsPerEm and drop MVAR."""
    upem = float(font["head"].unitsPerEm)
    applied: Dict[str, int] = {}
    if "hhea" in font:
        hhea = font["hhea"]
        if "hhea_ascent" in ratios:
            hhea.ascent = int(round(ratios["hhea_ascent"] * upem))
            applied["hhea_ascent"] = hhea.ascent
        if "hhea_descent" in ratios:
            hhea.descent = int(round(ratios["hhea_descent"] * upem))
            applied["hhea_descent"] = hhea.descent
        if "hhea_lineGap" in ratios:
            hhea.lineGap = max(0, int(round(ratios["hhea_lineGap"] * upem)))
            applied["hhea_lineGap"] = hhea.lineGap
    if "OS/2" in font:
        os2 = font["OS/2"]
        if "os2_sTypoAscender" in ratios:
            os2.sTypoAscender = int(round(ratios["os2_sTypoAscender"] * upem))
            applied["os2_sTypoAscender"] = os2.sTypoAscender
        if "os2_sTypoDescender" in ratios:
            os2.sTypoDescender = int(round(ratios["os2_sTypoDescender"] * upem))
            applied["os2_sTypoDescender"] = os2.sTypoDescender
        if "os2_sTypoLineGap" in ratios:
            os2.sTypoLineGap = max(0, int(round(ratios["os2_sTypoLineGap"] * upem)))
            applied["os2_sTypoLineGap"] = os2.sTypoLineGap
        if "os2_usWinAscent" in ratios:
            os2.usWinAscent = max(0, int(round(ratios["os2_usWinAscent"] * upem)))
            applied["os2_usWinAscent"] = os2.usWinAscent
        if "os2_usWinDescent" in ratios:
            os2.usWinDescent = max(0, int(round(ratios["os2_usWinDescent"] * upem)))
            applied["os2_usWinDescent"] = os2.usWinDescent
    if "MVAR" in font:
        del font["MVAR"]
    return applied


def apply_font_metrics_adjustments(
    font: TTFont,
    *,
    scale: float = 1.0,
    y_offset_pct: float = 0.0,
    align_metrics_ratios: Optional[Dict[str, float]] = None,
    scale_via_upem: bool = True,
) -> Dict[str, object]:
    """Apply scale -> y-shift -> vertical-metrics alignment -> drop DSIG in exact order."""
    scale_f = float(scale)
    y_pct = float(y_offset_pct)
    report: Dict[str, object] = {
        "scale": scale_f,
        "y_offset_pct": y_pct,
        "scale_via_upem": scale_via_upem,
        "aligned_vertical_metrics": False,
    }
    if abs(scale_f - 1.0) > 1e-6:
        orig_upem = int(font["head"].unitsPerEm)
        if scale_via_upem:
            new_upem = max(16, min(16384, int(round(orig_upem / scale_f))))
            font["head"].unitsPerEm = new_upem
            report["orig_upem"] = orig_upem
            report["new_upem"] = new_upem
        else:
            scaled_upem = max(16, min(16384, int(round(orig_upem * scale_f))))
            scale_upem(font, scaled_upem)
            font["head"].unitsPerEm = orig_upem
            report["scaled_outline_upem"] = scaled_upem
            report["upem"] = orig_upem

    if abs(y_pct) > 1e-6:
        report["y_shift_units"] = shift_font_vertical(font, y_pct)

    if align_metrics_ratios:
        report["vertical_metrics"] = apply_vertical_metrics_ratios(font, align_metrics_ratios)
        report["aligned_vertical_metrics"] = True

    if "DSIG" in font:
        del font["DSIG"]
    return report


def subset_font_to_codepoints(
    src_path: Path,
    dst_path: Path,
    keep_codepoints: Optional[Set[int]] = None,
    exclude_codepoints: Optional[Set[int]] = None,
    target_upem: Optional[int] = None,
    weight_class: Optional[int] = None,
    scale: float = 1.0,
    y_offset_pct: float = 0.0,
    align_metrics_ratios: Optional[Dict[str, float]] = None,
    scale_via_upem: bool = False,
) -> Path:
    """Subset a font to a specific codepoint set and optionally normalize UPM/scale/y-offset."""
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

        if (
            abs(float(scale) - 1.0) > 1e-6
            or abs(float(y_offset_pct)) > 1e-6
            or align_metrics_ratios
        ):
            apply_font_metrics_adjustments(
                font,
                scale=scale,
                y_offset_pct=y_offset_pct,
                align_metrics_ratios=align_metrics_ratios,
                scale_via_upem=scale_via_upem,
            )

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


def filter_font_cmap(
    font: TTFont,
    keep_codepoints: Optional[Set[int]] = None,
    exclude_codepoints: Optional[Set[int]] = None,
) -> int:
    """Filter all cmap subtables in-place by keep/exclude codepoint sets."""
    if "cmap" not in font:
        raise ValueError("Font is missing cmap table.")
    removed = 0
    for table in font["cmap"].tables:
        if not hasattr(table, "cmap") or not table.cmap:
            continue
        to_remove = [
            cp
            for cp in table.cmap
            if (keep_codepoints is not None and cp not in keep_codepoints)
            or (exclude_codepoints is not None and cp in exclude_codepoints)
        ]
        for cp in to_remove:
            del table.cmap[cp]
            removed += 1
    if not (font.getBestCmap() or {}):
        raise ValueError("Filtering cmap resulted in 0 mapped codepoints.")
    return removed


def find_variable_font(
    role_name: str,
    input_path: Path,
    work_dir: Path,
) -> Optional[Path]:
    """Return the best upright variable font with a wght axis for a role, or None."""
    files = collect_font_files(input_path, work_dir / f"extract_{role_name}")
    vf_files = [
        p for p in files if not ITALIC_PATTERN.search(p.stem) and is_variable_font(p)
    ]
    if not vf_files:
        return None
    return sorted(
        vf_files, key=lambda p: (0 if p.suffix.lower() == ".ttf" else 1, len(p.name))
    )[0]


def prepare_single_vf(
    src_path: Path,
    dst_path: Path,
    keep_codepoints: Optional[Set[int]] = None,
    exclude_codepoints: Optional[Set[int]] = None,
    custom_axes: Optional[Dict[str, float]] = None,
    scale: float = 1.0,
    y_offset_pct: float = 0.0,
    align_metrics_ratios: Optional[Dict[str, float]] = None,
) -> Dict[str, object]:
    """Pin non-wght axes (with optional custom values), normalize wght to CSS 100..900 via avar, filter cmap, adjust metrics, and save VF."""
    with TTFont(str(src_path)) as vf:
        pin_axes, applied, ignored = _resolve_vf_pin_axes(
            vf, custom_axes=custom_axes, font_label=src_path.name
        )
        if pin_axes:
            logger.info(
                "Pinning non-wght axes in %s: %s%s",
                src_path.name,
                pin_axes,
                f" (custom: {applied})" if applied else "",
            )
            font = instantiateVariableFont(vf, pin_axes, inplace=False)
        else:
            font = vf

        remap_info = normalize_vf_wght_axis(font)
        cmap_removed = 0
        if keep_codepoints is not None or exclude_codepoints is not None:
            cmap_removed = filter_font_cmap(
                font,
                keep_codepoints=keep_codepoints,
                exclude_codepoints=exclude_codepoints,
            )
        metrics_info = apply_font_metrics_adjustments(
            font,
            scale=scale,
            y_offset_pct=y_offset_pct,
            align_metrics_ratios=align_metrics_ratios,
            scale_via_upem=True,
        )

        w_axis = [a for a in font["fvar"].axes if a.axisTag == "wght"][0]
        min_w, max_w = float(w_axis.minValue), float(w_axis.maxValue)
        cmap_remaining = len(font.getBestCmap() or {})

        dst_path.parent.mkdir(parents=True, exist_ok=True)
        font.save(str(dst_path))

    return {
        "output": dst_path.name,
        "source": src_path.name,
        "pinned_axes": pin_axes,
        "custom_axes_applied": applied,
        "custom_axes_ignored": ignored,
        "metrics_adjust": metrics_info,
        "wght_remap": remap_info,
        "wght_bounds": [min_w, max_w],
        "cmap_removed": cmap_removed,
        "cmap_remaining": cmap_remaining,
    }


def _derive_italic_axes_from_vf(vf_path: Path) -> Optional[Dict[str, float]]:
    """Derive italic/slant axis coordinate from a single multi-axis VF, or None."""
    with TTFont(str(vf_path), lazy=True) as font:
        if "fvar" not in font:
            return None
        axes = {axis.axisTag: axis for axis in font["fvar"].axes}
    if "ital" in axes and float(axes["ital"].maxValue) > float(axes["ital"].defaultValue):
        return {"ital": float(axes["ital"].maxValue)}
    if "slnt" in axes and float(axes["slnt"].minValue) < float(axes["slnt"].defaultValue):
        return {"slnt": max(-12.0, float(axes["slnt"].minValue))}
    return None


def resolve_role_layer(
    role_name: str,
    input_path: Path,
    work_dir: Path,
    custom_axes: Optional[Dict[str, float]] = None,
    include_italic: bool = False,
) -> Tuple[Dict[str, object], Dict[str, object]]:
    """Resolve an input source into either a VF layer spec or a static-mapped layer spec (with optional italic)."""
    files = collect_font_files(input_path, work_dir / f"extract_{role_name}")
    vf_files = [
        p for p in files if not ITALIC_PATTERN.search(p.stem) and is_variable_font(p)
    ]
    italic_vfs = [
        p for p in files if ITALIC_PATTERN.search(p.stem) and is_variable_font(p)
    ]
    italic_statics = [
        p for p in files if ITALIC_PATTERN.search(p.stem) and p not in italic_vfs
    ]

    def _resolve_italic_spec(primary_vf: Optional[Path]) -> Tuple[Optional[Dict[str, object]], Optional[Dict[str, object]]]:
        if not include_italic:
            return None, None
        if italic_vfs:
            chosen = sorted(
                italic_vfs, key=lambda p: (0 if p.suffix.lower() == ".ttf" else 1, len(p.name))
            )[0]
            spec: Dict[str, object] = {"kind": "vf", "path": chosen}
            if custom_axes:
                spec["custom_axes"] = dict(custom_axes)
            return spec, {"mode": "variable-font", "source_file": chosen.name}
        if italic_statics:
            it_map = pick_best_static_mapping(italic_statics)
            it_unique = len({p.resolve() for p in it_map.values()})
            return (
                {"kind": "static", "weights": it_map},
                {"mode": "static-layered", "unique_files": it_unique, "weights": {str(w): p.name for w, p in it_map.items()}},
            )
        if primary_vf is not None and role_name in {"latin", "digits", "mono"}:
            derived = _derive_italic_axes_from_vf(primary_vf)
            if derived:
                merged_axes = {**(custom_axes or {}), **derived}
                return (
                    {"kind": "vf", "path": primary_vf, "custom_axes": merged_axes, "derived_from_axis": True},
                    {"mode": "variable-derived", "source_file": primary_vf.name, "derived_axes": derived},
                )
        return None, None

    if vf_files:
        vf_chosen = sorted(
            vf_files, key=lambda p: (0 if p.suffix.lower() == ".ttf" else 1, len(p.name))
        )[0]
        layer_spec: Dict[str, object] = {"kind": "vf", "path": vf_chosen}
        meta: Dict[str, object] = {"mode": "variable-font", "source_file": vf_chosen.name}
        if custom_axes:
            layer_spec["custom_axes"] = dict(custom_axes)
            meta["custom_axes"] = dict(custom_axes)
        it_spec, it_meta = _resolve_italic_spec(vf_chosen)
        if it_spec is not None:
            layer_spec["italic"] = it_spec
            meta["italic"] = it_meta
        return layer_spec, meta

    upright_statics = [p for p in files if p not in italic_vfs and p not in italic_statics]
    static_files = upright_statics or list(files)
    mapping = pick_best_static_mapping(static_files)
    unique_count = len({p.resolve() for p in mapping.values()})
    layer_spec = {"kind": "static", "weights": mapping}
    meta = {
        "mode": "static-layered",
        "unique_files": unique_count,
        "weights": {str(w): p.name for w, p in mapping.items()},
    }
    it_spec, it_meta = _resolve_italic_spec(None)
    if it_spec is not None:
        layer_spec["italic"] = it_spec
        meta["italic"] = it_meta
    return layer_spec, meta


def prepare_static_layer(
    prefix: str,
    weight_sources: Dict[int, Path],
    out_dir: Path,
    keep_codepoints: Optional[Set[int]] = None,
    exclude_codepoints: Optional[Set[int]] = None,
    scale: float = 1.0,
    y_offset_pct: float = 0.0,
    align_metrics_ratios: Optional[Dict[str, float]] = None,
) -> Tuple[Dict[str, object], Dict[str, object]]:
    """Emit deduplicated static font files (preserving TTF/OTF flavor) with filtered cmap and metrics."""
    out_dir.mkdir(parents=True, exist_ok=True)
    groups: Dict[Path, List[int]] = {}
    for w in TARGET_WEIGHTS:
        src = Path(weight_sources[w]).resolve()
        groups.setdefault(src, []).append(w)

    used_reps: Set[int] = set()
    files_meta: List[Dict[str, object]] = []
    file_reports: List[Dict[str, object]] = []
    weight_map: Dict[int, str] = {}
    weight_paths: Dict[int, Path] = {}

    for src_path, group_weights in groups.items():
        detected = detect_font_weight(src_path)
        if detected in group_weights and detected not in used_reps:
            rep_w = int(detected)
        elif 400 in group_weights and 400 not in used_reps:
            rep_w = 400
        else:
            mid = group_weights[len(group_weights) // 2]
            rep_w = mid if mid not in used_reps else next(w for w in group_weights if w not in used_reps)
        used_reps.add(rep_w)

        with TTFont(str(src_path), lazy=True) as probe:
            ext = ".otf" if ("CFF " in probe or "CFF2" in probe) else ".ttf"
        fname = f"{prefix}-{rep_w}{ext}"
        dst_path = out_dir / fname

        if keep_codepoints is not None:
            subset_font_to_codepoints(
                src_path,
                dst_path,
                keep_codepoints=keep_codepoints,
                exclude_codepoints=exclude_codepoints,
                weight_class=None,
                scale=scale,
                y_offset_pct=y_offset_pct,
                align_metrics_ratios=align_metrics_ratios,
                scale_via_upem=True,
            )
            with TTFont(str(dst_path), lazy=True) as out_f:
                cmap_remaining = len(out_f.getBestCmap() or {})
            cmap_removed = None
        else:
            with TTFont(str(src_path)) as font:
                cmap_removed = 0
                if exclude_codepoints:
                    cmap_removed = filter_font_cmap(font, exclude_codepoints=exclude_codepoints)
                apply_font_metrics_adjustments(
                    font,
                    scale=scale,
                    y_offset_pct=y_offset_pct,
                    align_metrics_ratios=align_metrics_ratios,
                    scale_via_upem=True,
                )
                cmap_remaining = len(font.getBestCmap() or {})
                font.save(str(dst_path))

        files_meta.append(
            {
                "filename": fname,
                "path": dst_path,
                "weights": list(group_weights),
                "source": src_path.name,
            }
        )
        file_reports.append(
            {
                "output": fname,
                "source": src_path.name,
                "weights": list(group_weights),
                "ext": ext,
                "cmap_removed": cmap_removed,
                "cmap_remaining": cmap_remaining,
            }
        )
        for w in group_weights:
            weight_map[w] = fname
            weight_paths[w] = dst_path

    layer_dict: Dict[str, object] = {
        "kind": "static",
        "files": files_meta,
        "weight_map": weight_map,
        "weight_paths": weight_paths,
    }
    report_dict: Dict[str, object] = {
        "kind": "static",
        "unique_files": len(files_meta),
        "metrics_adjust": {
            "scale": float(scale),
            "y_offset_pct": float(y_offset_pct),
            "aligned_vertical_metrics": bool(align_metrics_ratios),
        },
        "files": file_reports,
    }
    return layer_dict, report_dict


def _role_layer_key(spec: Optional[Dict[str, object]]) -> Optional[Tuple[object, ...]]:
    if spec is None:
        return None
    scale_raw = spec.get("scale", 1.0)
    scale_key = "auto" if scale_raw == "auto" else round(float(scale_raw or 1.0), 6)
    y_key = round(float(spec.get("y_offset_pct", 0.0) or 0.0), 6)
    it_spec = spec.get("italic")
    it_key = _role_layer_key(it_spec) if isinstance(it_spec, dict) else None
    if spec.get("kind", "vf") == "vf":
        axes_key = tuple(sorted((str(k), round(float(v), 6)) for k, v in (spec.get("custom_axes") or {}).items()))
        return ("vf", Path(spec["path"]).resolve(), axes_key, scale_key, y_key, it_key)
    weights = spec["weights"]
    return ("static", tuple((w, Path(weights[w]).resolve()) for w in TARGET_WEIGHTS), scale_key, y_key, it_key)


def _spec_reference_path(spec: Optional[Dict[str, object]]) -> Optional[Path]:
    if spec is None:
        return None
    if spec.get("kind", "vf") == "vf":
        return Path(spec["path"])
    weights = spec.get("weights") or {}
    return Path(weights[400]) if 400 in weights else (Path(next(iter(weights.values()))) if weights else None)


def _build_single_layer(
    role: str,
    prefix: str,
    spec: Dict[str, object],
    out_dir: Path,
    *,
    keep_cps: Optional[Set[int]],
    excl_cps: Optional[Set[int]],
    scale_val: float,
    y_off_val: float,
    align_ratios: Optional[Dict[str, float]],
) -> Tuple[Dict[str, object], Dict[str, object]]:
    if spec.get("kind", "vf") == "vf":
        fname = f"{prefix}-VF.ttf"
        dst = out_dir / fname
        meta = prepare_single_vf(
            Path(spec["path"]),
            dst,
            keep_codepoints=keep_cps,
            exclude_codepoints=excl_cps,
            custom_axes=spec.get("custom_axes"),
            scale=scale_val,
            y_offset_pct=y_off_val,
            align_metrics_ratios=align_ratios,
        )
        min_w, max_w = meta["wght_bounds"]
        layer_dict: Dict[str, object] = {
            "kind": "vf",
            "role": role,
            "filename": fname,
            "path": dst,
            "min_wght": min_w,
            "max_wght": max_w,
        }
        report_dict: Dict[str, object] = {"role": role, "kind": "vf", **meta}
    else:
        layer_dict, rep = prepare_static_layer(
            prefix,
            spec["weights"],
            out_dir,
            keep_codepoints=keep_cps,
            exclude_codepoints=excl_cps,
            scale=scale_val,
            y_offset_pct=y_off_val,
            align_metrics_ratios=align_ratios,
        )
        layer_dict["role"] = role
        report_dict = {"role": role, **rep}

    it_spec = spec.get("italic")
    if isinstance(it_spec, dict):
        it_layer, it_rep = _build_single_layer(
            role,
            f"{prefix}-Italic",
            {**it_spec, "italic": None},
            out_dir,
            keep_cps=keep_cps,
            excl_cps=excl_cps,
            scale_val=scale_val,
            y_off_val=y_off_val,
            align_ratios=align_ratios,
        )
        layer_dict["italic"] = it_layer
        report_dict["italic"] = it_rep
    return layer_dict, report_dict


def build_mono_layer(
    out_dir: Path,
    mono_layer: Dict[str, object],
    strip_pua: bool = True,
) -> Tuple[Dict[str, object], Dict[str, object]]:
    """Build standalone monospace layer (with optional italic) for <family name='monospace'>."""
    out_dir.mkdir(parents=True, exist_ok=True)
    pua_set = expand_ranges(PUA_RANGES) if strip_pua else set()
    return _build_single_layer(
        "mono",
        "CustomMono",
        mono_layer,
        out_dir,
        keep_cps=None,
        excl_cps=(pua_set or None),
        scale_val=1.0,
        y_off_val=0.0,
        align_ratios=None,
    )


def build_layered_fonts(
    out_dir: Path,
    cjk_layer: Optional[Dict[str, object]],
    latin_layer: Optional[Dict[str, object]],
    digits_layer: Optional[Dict[str, object]],
    strip_pua: bool = True,
    digits_include_punct: bool = False,
    align_metrics: bool = False,
) -> Tuple[List[Dict[str, object]], Dict[str, object]]:
    """Build mutually exclusive font layers (Digits -> Latin -> CJK) mixing VF and static sources."""
    out_dir.mkdir(parents=True, exist_ok=True)

    digits_set = set(DIGITS_BASE_CODEPOINTS)
    if digits_include_punct:
        digits_set |= DIGITS_PUNCT_CODEPOINTS
    latin_set = expand_ranges(LATIN_RANGES) - digits_set
    pua_set = expand_ranges(PUA_RANGES) if strip_pua else set()

    ref_cjk_path = _spec_reference_path(cjk_layer)
    cjk_metrics_ratios = (
        extract_vertical_metrics_ratios(ref_cjk_path)
        if align_metrics and ref_cjk_path is not None
        else None
    )

    layers: List[Dict[str, object]] = []
    layer_reports: List[Dict[str, object]] = []

    def _resolve_layer_scale(role: str, spec: Dict[str, object]) -> float:
        raw_scale = spec.get("scale", 1.0)
        if raw_scale == "auto":
            if ref_cjk_path is None:
                logger.warning("Cannot compute auto scale for %s without a CJK reference font; using 1.0.", role)
                return 1.0
            tgt_path = _spec_reference_path(spec)
            computed = compute_auto_scale_factor(ref_cjk_path, tgt_path) if tgt_path else None
            if computed is None:
                logger.warning("Could not measure cap height for auto scale on %s; using 1.0.", role)
                return 1.0
            logger.info("Computed auto scale for %s: %s", role, computed)
            return computed
        return float(raw_scale if raw_scale is not None else 1.0)

    def _emit_layer(
        role: str,
        prefix: str,
        spec: Dict[str, object],
        keep_cps: Optional[Set[int]],
        excl_cps: Optional[Set[int]],
    ) -> None:
        is_cjk = role == "cjk"
        scale_val = 1.0 if is_cjk else _resolve_layer_scale(role, spec)
        y_off_val = 0.0 if is_cjk else float(spec.get("y_offset_pct", 0.0) or 0.0)
        align_ratios = None if is_cjk else cjk_metrics_ratios
        layer_dict, report_dict = _build_single_layer(
            role,
            prefix,
            spec,
            out_dir,
            keep_cps=keep_cps,
            excl_cps=excl_cps,
            scale_val=scale_val,
            y_off_val=y_off_val,
            align_ratios=align_ratios,
        )
        layers.append(layer_dict)
        layer_reports.append(report_dict)

    cjk_key = _role_layer_key(cjk_layer)
    lat_key = _role_layer_key(latin_layer)
    dig_key = _role_layer_key(digits_layer)
    distinct_keys = {k for k in (cjk_key, lat_key, dig_key) if k is not None}

    if len(distinct_keys) == 1:
        if cjk_layer is not None:
            _emit_layer("cjk", "CustomMain", cjk_layer, None, pua_set or None)
        elif latin_layer is not None:
            _emit_layer("latin", "CustomLatin", latin_layer, latin_set | digits_set, pua_set or None)
        elif digits_layer is not None:
            _emit_layer("digits", "CustomDigits", digits_layer, digits_set, pua_set or None)
    else:
        if digits_layer is not None and dig_key != lat_key and dig_key != cjk_key:
            _emit_layer("digits", "CustomDigits", digits_layer, digits_set, pua_set or None)

        if latin_layer is not None and lat_key != cjk_key:
            lat_keep = set(latin_set)
            if digits_layer is None or dig_key == lat_key:
                lat_keep |= digits_set
            _emit_layer("latin", "CustomLatin", latin_layer, lat_keep, pua_set or None)

        if cjk_layer is not None:
            cjk_excl = set(pua_set)
            if latin_layer is not None and lat_key != cjk_key:
                cjk_excl |= latin_set
            if digits_layer is not None and dig_key != cjk_key:
                cjk_excl |= digits_set
            _emit_layer("cjk", "CustomCJK", cjk_layer, None, cjk_excl or None)

    kinds = {str(layer.get("kind", "vf")) for layer in layers}
    if kinds == {"vf"}:
        mode = "variable-font"
    elif kinds == {"static"}:
        mode = "static-layered"
    else:
        mode = "hybrid-layered"

    return layers, {
        "mode": mode,
        "strip_pua": strip_pua,
        "digits_include_punct": digits_include_punct,
        "align_metrics": bool(align_metrics and ref_cjk_path is not None),
        "layers": layer_reports,
    }


def build_vf_fonts(
    out_dir: Path,
    cjk_vf: Optional[Path],
    latin_vf: Optional[Path],
    digits_vf: Optional[Path],
    strip_pua: bool = True,
    digits_include_punct: bool = False,
) -> Tuple[List[Dict[str, object]], Dict[str, object]]:
    """Build true Variable Font layers (priority order: Digits -> Latin -> CJK)."""
    return build_layered_fonts(
        out_dir=out_dir,
        cjk_layer={"kind": "vf", "path": cjk_vf} if cjk_vf is not None else None,
        latin_layer={"kind": "vf", "path": latin_vf} if latin_vf is not None else None,
        digits_layer={"kind": "vf", "path": digits_vf} if digits_vf is not None else None,
        strip_pua=strip_pua,
        digits_include_punct=digits_include_punct,
    )


def build_cjk_fallback_font(
    fallback_path: Path,
    main_weight_fonts: Dict[int, Path],
    out_path: Path,
    strip_pua: bool = True,
    weight_class: int = 400,
    extra_covered_fonts: Sequence[Path] = (),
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

    extra_cmap: Set[int] = set()
    for extra_path in extra_covered_fonts:
        with TTFont(str(extra_path), lazy=True) as ef:
            extra_cmap |= set((ef.getBestCmap() or {}).keys())

    per_weight_missing: Dict[str, int] = {}
    union_missing: Set[int] = set()
    for w in TARGET_WEIGHTS:
        main_path = main_weight_fonts.get(w)
        if main_path is None:
            continue
        with TTFont(str(main_path), lazy=True) as main_font:
            main_cmap = set((main_font.getBestCmap() or {}).keys()) | extra_cmap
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
    latin_scale: float = 1.0,
    digits_scale: float = 1.0,
    latin_y_offset: float = 0.0,
    digits_y_offset: float = 0.0,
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
            "latin_scale": float(latin_scale),
            "digits_scale": float(digits_scale),
            "latin_y_offset": float(latin_y_offset),
            "digits_y_offset": float(digits_y_offset),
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
    lat_scale = float(task.get("latin_scale", 1.0))
    dig_scale = float(task.get("digits_scale", 1.0))
    lat_y = float(task.get("latin_y_offset", 0.0))
    dig_y = float(task.get("digits_y_offset", 0.0))
    lat_custom = abs(lat_scale - 1.0) > 1e-6 or abs(lat_y) > 1e-6
    dig_custom = abs(dig_scale - 1.0) > 1e-6 or abs(dig_y) > 1e-6
    any_custom_metrics = lat_custom or dig_custom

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
    if len(distinct_sources) == 1 and not (cjk_p is not None and any_custom_metrics):
        src = next(p for p in (cjk_p, lat_p, dig_p) if p is not None)
        if cjk_p is None:
            # Latin-only / Digits-only mode (CJK=keep): restrict to Latin+Digits so MFGA handles CJK
            keep = set()
            if lat_p is not None:
                keep |= latin_set | digits_set
            elif dig_p is not None:
                keep |= digits_set
            if not (lat_p is not None and dig_p is not None and (abs(dig_scale - lat_scale) > 1e-6 or abs(dig_y - lat_y) > 1e-6)):
                use_scale = lat_scale if lat_p is not None else dig_scale
                use_y = lat_y if lat_p is not None else dig_y
                subset_font_to_codepoints(
                    src,
                    final_path,
                    keep_codepoints=keep,
                    exclude_codepoints=pua_set,
                    weight_class=w,
                    scale=use_scale,
                    y_offset_pct=use_y,
                    scale_via_upem=False,
                )
                return w, {
                    "strategy": "single-subset",
                    "source": src.name,
                }
        else:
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

    dig_differs_from_lat = (
        lat_p is None
        or dig_p is None
        or dig_p.resolve() != lat_p.resolve()
        or abs(dig_scale - lat_scale) > 1e-6
        or abs(dig_y - lat_y) > 1e-6
    )
    dig_emitted = False
    lat_emitted = False
    lat_includes_digits = False

    if dig_p is not None and dig_differs_from_lat and (cjk_p is None or dig_p.resolve() != cjk_p.resolve() or dig_custom):
        dig_sub = tmp_dir / "digits.ttf"
        subset_font_to_codepoints(
            dig_p,
            dig_sub,
            keep_codepoints=digits_set,
            exclude_codepoints=pua_set,
            target_upem=target_upem,
            weight_class=w,
            scale=dig_scale,
            y_offset_pct=dig_y,
            scale_via_upem=False,
        )
        merge_inputs.append(dig_sub)
        dig_emitted = True

    if lat_p is not None and (cjk_p is None or lat_p.resolve() != cjk_p.resolve() or lat_custom):
        lat_keep = set(latin_set)
        if dig_p is None or not dig_differs_from_lat:
            lat_keep |= digits_set
            lat_includes_digits = True
        lat_sub = tmp_dir / "latin.ttf"
        subset_font_to_codepoints(
            lat_p,
            lat_sub,
            keep_codepoints=lat_keep,
            exclude_codepoints=pua_set,
            target_upem=target_upem,
            weight_class=w,
            scale=lat_scale,
            y_offset_pct=lat_y,
            scale_via_upem=False,
        )
        merge_inputs.append(lat_sub)
        lat_emitted = True

    if cjk_p is not None:
        cjk_exclude = set(pua_set)
        if lat_emitted:
            cjk_exclude |= latin_set
        if dig_emitted or (lat_emitted and lat_includes_digits):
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
