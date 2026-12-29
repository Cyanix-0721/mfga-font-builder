#!/usr/bin/env python3
"""Generate a multi-weight PNG preview specimen from built MFGA fonts using Pillow."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from fontTools.ttLib import TTFont

logger = logging.getLogger("mfga.preview")

PREVIEW_WEIGHTS: Tuple[int, ...] = (100, 200, 300, 400, 500, 600, 700, 800, 900)
WEIGHT_SAMPLE_TEXT = "永国字重测试  AaBbGgRrQq  0123456789  +-.,:/%()"
BIG_DIGITS_SAMPLE = "22:30   2026/12/29   ¥1,234.56   89%"
PARAGRAPH_SAMPLE_LINES: Tuple[str, ...] = (
    "中英数混排：Android 15 可变字重与基线对齐测试，支持 100–900 连续调节。",
    "The quick brown fox jumps over 0123456789 lazy dogs — Hello MFGA!",
)

_CJK_SAMPLE_RANGES: Tuple[Tuple[int, int], ...] = (
    (0x3400, 0x4DBF),   # CJK Extension A
    (0x4E00, 0x9FFF),   # CJK Unified Ideographs
    (0x20000, 0x2CEAF), # CJK Extensions B-E
    (0x2CEB0, 0x323AF), # CJK Extensions F-H
)

_WEIGHT_LABELS: Dict[int, str] = {
    100: "Thin",
    200: "XLight",
    300: "Light",
    400: "Regular",
    500: "Medium",
    600: "SemiBold",
    700: "Bold",
    800: "XBold",
    900: "Black",
}


def extract_fallback_sample_chars(
    fallback_path: Path,
    max_chars: int = 24,
) -> Tuple[str, int]:
    """Sample representative characters (preferring CJK ranges) from a fallback font."""
    with TTFont(str(fallback_path), lazy=True) as font:
        cmap = font.getBestCmap() or {}
    total = len(cmap)
    if total == 0 or max_chars <= 0:
        return "", total

    all_cps = sorted(cmap.keys())
    cjk_pool = [
        cp
        for cp in all_cps
        if any(lo <= cp <= hi for lo, hi in _CJK_SAMPLE_RANGES)
    ]
    pool = cjk_pool if cjk_pool else [cp for cp in all_cps if cp >= 0x21]
    if not pool:
        return "", total

    if len(pool) <= max_chars:
        picked = pool
    elif max_chars == 1:
        picked = [pool[0]]
    else:
        n = len(pool)
        picked = [pool[round(i * (n - 1) / (max_chars - 1))] for i in range(max_chars)]

    return " ".join(chr(cp) for cp in picked), total


class LayeredFontRenderer:
    """Route characters across VF or static font layers by cmap and align on one baseline."""

    def __init__(
        self,
        *,
        mode: str,
        vf_layers: Optional[List[Dict[str, object]]] = None,
        static_weight_fonts: Optional[Dict[int, Path]] = None,
        fallback_fonts: Sequence[Path] = (),
    ) -> None:
        self.mode = mode
        self._layer_specs: List[Dict[str, object]] = list(vf_layers or [])
        self.vf_layers = [
            Path(layer["path"])
            for layer in self._layer_specs
            if layer.get("kind", "vf") == "vf" and layer.get("path") is not None and Path(layer["path"]).is_file()
        ]
        self.static_weight_fonts = {
            int(w): Path(p)
            for w, p in (static_weight_fonts or {}).items()
            if p is not None and Path(p).is_file()
        }
        self.fallback_fonts = [Path(p) for p in fallback_fonts if Path(p).is_file()]

        self._cmaps: Dict[Path, set[int]] = {}
        self._axes: Dict[Path, List[Tuple[str, float, float, float]]] = {}
        self._font_cache: Dict[Tuple[str, int, int], object] = {}

        unique_paths: set[Path] = set(self.vf_layers) | set(self.static_weight_fonts.values()) | set(self.fallback_fonts)
        for layer in self._layer_specs:
            if layer.get("kind") == "static":
                for p in (layer.get("weight_paths") or {}).values():
                    if p is not None and Path(p).is_file():
                        unique_paths.add(Path(p))
        for p in unique_paths:
            self._inspect_font(p)

    def _inspect_font(self, path: Path) -> None:
        try:
            with TTFont(str(path), lazy=True) as font:
                self._cmaps[path] = set((font.getBestCmap() or {}).keys())
                if "fvar" in font:
                    self._axes[path] = [
                        (
                            axis.axisTag,
                            float(axis.minValue),
                            float(axis.defaultValue),
                            float(axis.maxValue),
                        )
                        for axis in font["fvar"].axes
                    ]
                else:
                    self._axes[path] = []
        except Exception as exc:
            logger.debug("Skipping unreadable preview font %s: %s", path, exc)
            self._cmaps[path] = set()
            self._axes[path] = []

    def _font_chain_for_weight(self, weight: int) -> List[Path]:
        chain: List[Path] = []
        if self._layer_specs and self.mode in {"variable-font", "hybrid-layered", "static-layered"}:
            for layer in self._layer_specs:
                if layer.get("kind", "vf") == "vf":
                    p = layer.get("path")
                    if p is not None and Path(p).is_file():
                        chain.append(Path(p))
                else:
                    wp = {int(k): Path(v) for k, v in (layer.get("weight_paths") or {}).items() if Path(v).is_file()}
                    if wp:
                        chosen = wp[weight] if weight in wp else wp[min(wp.keys(), key=lambda w: abs(w - weight))]
                        chain.append(chosen)
        elif self.static_weight_fonts:
            if weight in self.static_weight_fonts:
                chain.append(self.static_weight_fonts[weight])
            else:
                nearest = min(
                    self.static_weight_fonts.keys(),
                    key=lambda w: abs(w - weight),
                )
                chain.append(self.static_weight_fonts[nearest])
        elif self.vf_layers:
            chain.extend(self.vf_layers)
        chain.extend(self.fallback_fonts)
        return chain

    def split_runs(self, text: str, weight: int) -> List[Tuple[Optional[Path], str]]:
        """Split text into contiguous runs assigned to the first layer covering each codepoint."""
        if not text:
            return []
        chain = self._font_chain_for_weight(weight)
        runs: List[Tuple[Optional[Path], str]] = []
        current_font: Optional[Path] = None
        buf: List[str] = []

        for ch in text:
            cp = ord(ch)
            chosen: Optional[Path] = None
            if cp == 0x20 and current_font is not None and 0x20 in self._cmaps.get(current_font, ()):
                chosen = current_font
            else:
                for cand in chain:
                    if cp in self._cmaps.get(cand, ()):
                        chosen = cand
                        break

            if buf and chosen == current_font:
                buf.append(ch)
            else:
                if buf:
                    runs.append((current_font, "".join(buf)))
                current_font = chosen
                buf = [ch]

        if buf:
            runs.append((current_font, "".join(buf)))
        return runs

    def get_pil_font(self, path: Optional[Path], size: int, weight: int):
        """Load and cache a Pillow font instance with VF wght axis clamped if present."""
        from PIL import ImageFont

        if path is None:
            return ImageFont.load_default(size=size)

        key = (str(path), size, weight)
        if key in self._font_cache:
            return self._font_cache[key]

        ft = ImageFont.truetype(str(path), size=size)
        axes = self._axes.get(path, [])
        if axes and hasattr(ft, "set_variation_by_axes"):
            coords = [
                max(min_v, min(max_v, float(weight))) if tag == "wght" else default_v
                for tag, min_v, default_v, max_v in axes
            ]
            try:
                ft.set_variation_by_axes(coords)
            except Exception as exc:
                logger.debug(
                    "Could not set variation axes %s on %s: %s",
                    coords,
                    path.name,
                    exc,
                )
        self._font_cache[key] = ft
        return ft

    def draw_mixed_text(
        self,
        draw,
        xy: Tuple[float, float],
        text: str,
        *,
        weight: int,
        size: int,
        fill: Tuple[int, int, int],
        max_width: Optional[float] = None,
    ) -> float:
        """Draw multi-layer text aligned to a single mathematical baseline (anchor='ls')."""
        cursor_x, baseline_y = float(xy[0]), float(xy[1])
        start_x = cursor_x
        runs = self.split_runs(text, weight)

        for font_path, segment in runs:
            pil_font = self.get_pil_font(font_path, size=size, weight=weight)
            seg_width = float(draw.textlength(segment, font=pil_font))
            if max_width is not None and (cursor_x - start_x) + seg_width > max_width:
                remaining = max_width - (cursor_x - start_x)
                clipped: List[str] = []
                for ch in segment:
                    ch_w = float(draw.textlength(ch, font=pil_font))
                    if ch_w > remaining:
                        break
                    clipped.append(ch)
                    remaining -= ch_w
                if clipped:
                    part = "".join(clipped)
                    draw.text((cursor_x, baseline_y), part, font=pil_font, fill=fill, anchor="ls")
                    cursor_x += float(draw.textlength(part, font=pil_font))
                break
            draw.text((cursor_x, baseline_y), segment, font=pil_font, fill=fill, anchor="ls")
            cursor_x += seg_width

        return cursor_x


def _build_subtitle_lines(
    mode: str,
    inputs_summary: Dict[str, object],
    vf_layers: Optional[List[Dict[str, object]]],
    ui_font,
    draw,
    max_width: float,
) -> List[str]:
    mode_labels = {
        "variable-font": "True VF",
        "hybrid-layered": "Hybrid VF+Static",
        "static-layered": "Static Layered",
    }
    mode_label = mode_labels.get(mode, "Static 100-900")
    parts = [
        f"Mode: {mode_label}",
        f"CJK: {inputs_summary.get('cjk', 'keep')}",
        f"Latin: {inputs_summary.get('latin', 'follow-cjk')}",
        f"Digits: {inputs_summary.get('digits', 'follow-latin')}",
    ]
    fb = inputs_summary.get("cjk_fallback")
    if fb and str(fb).lower() not in {"none", "keep", ""}:
        parts.append(f"Fallback: {fb}")
    mono = inputs_summary.get("mono")
    if mono and str(mono).lower() not in {"none", "keep", ""}:
        parts.append(f"Mono: {mono}")
    vf_axes = inputs_summary.get("vf_axes")
    if vf_axes and str(vf_axes).strip():
        parts.append(f"Axes: {vf_axes}")
    metrics = inputs_summary.get("metrics")
    if metrics and str(metrics).strip():
        parts.append(f"Scale: {metrics}")
    if vf_layers:
        layer_labels: List[str] = []
        for layer in vf_layers:
            if layer.get("kind", "vf") == "vf":
                if layer.get("filename"):
                    layer_labels.append(str(layer["filename"]))
            else:
                files = layer.get("files") or []
                role = str(layer.get("role") or "static")
                if len(files) == 1 and files[0].get("filename"):
                    layer_labels.append(str(files[0]["filename"]))
                elif files:
                    layer_labels.append(f"{role}({len(files)} static)")
        if layer_labels:
            parts.append(f"Layers: {', '.join(layer_labels)}")

    sep = "  |  "
    lines: List[str] = []
    cur = ""
    for part in parts:
        candidate = f"{cur}{sep}{part}" if cur else part
        if float(draw.textlength(candidate, font=ui_font)) <= max_width:
            cur = candidate
        else:
            if cur:
                lines.append(cur)
            if float(draw.textlength(part, font=ui_font)) <= max_width:
                cur = part
            else:
                trimmed = part
                while len(trimmed) > 3 and float(draw.textlength(trimmed + "...", font=ui_font)) > max_width:
                    trimmed = trimmed[:-1]
                cur = trimmed + "..."
    if cur:
        lines.append(cur)
    return lines


def generate_preview_image(
    out_path: Path,
    *,
    mode: str,
    module_name: str,
    inputs_summary: Dict[str, object],
    vf_layers: Optional[List[Dict[str, object]]] = None,
    static_weight_fonts: Optional[Dict[int, Path]] = None,
    fallback_font: Optional[Path] = None,
    extra_fallback_fonts: Sequence[Path] = (),
    mono_layer: Optional[Dict[str, object]] = None,
    width: int = 1440,
) -> Dict[str, object]:
    """Render a specimen PNG showing weights 100-900, light/dark samples, and CJK fallback."""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        logger.warning("Pillow is not installed; skipping preview image generation.")
        return {"generated": False, "reason": "pillow-not-installed"}

    has_fallback = fallback_font is not None and Path(fallback_font).is_file()
    fallback_sample = ""
    fallback_total = 0
    fallback_chars: List[str] = []
    if has_fallback:
        fallback_sample, fallback_total = extract_fallback_sample_chars(Path(fallback_font), max_chars=24)
        fallback_chars = fallback_sample.split(" ") if fallback_sample else []

    fallbacks_chain: List[Path] = [Path(p) for p in extra_fallback_fonts if Path(p).is_file()]
    if has_fallback:
        fallbacks_chain.append(Path(fallback_font))

    renderer = LayeredFontRenderer(
        mode=mode,
        vf_layers=vf_layers,
        static_weight_fonts=static_weight_fonts,
        fallback_fonts=fallbacks_chain,
    )

    margin = 44
    inner_pad = 34
    card_w = width - margin * 2
    ui_section = ImageFont.load_default(size=16)
    ui_meta = ImageFont.load_default(size=17)
    ui_weight = ImageFont.load_default(size=18)
    ui_badge = ImageFont.load_default(size=14)

    probe_draw = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    subtitle_lines = _build_subtitle_lines(
        mode, inputs_summary, vf_layers, ui_meta, probe_draw, float(card_w)
    )
    header_h = 104 + max(1, len(subtitle_lines)) * 26
    section_gap = 28
    label_gap = 12

    weight_row_h = 60
    weights_card_h = 34 + len(PREVIEW_WEIGHTS) * weight_row_h + 24

    specimen_card_h = 204
    specimen_gap = 18

    italic_layers = [
        layer["italic"]
        for layer in (vf_layers or [])
        if isinstance(layer.get("italic"), dict)
    ]
    has_italic_card = bool(italic_layers)
    italic_card_h = 136 if has_italic_card else 0

    has_mono_card = mono_layer is not None
    mono_italic = (
        mono_layer["italic"]
        if mono_layer is not None and isinstance(mono_layer.get("italic"), dict)
        else None
    )
    mono_card_h = (132 if mono_italic is not None else 88) if has_mono_card else 0

    fallback_lines: List[str] = []
    if fallback_chars:
        fallback_lines.append("  ".join(fallback_chars[:12]))
        if len(fallback_chars) > 12:
            fallback_lines.append("  ".join(fallback_chars[12:]))
    fallback_card_h = (36 + len(fallback_lines) * 60 + 26) if fallback_lines else 0

    total_h = (
        header_h
        + section_gap
        + 26
        + label_gap
        + weights_card_h
        + section_gap
        + 26
        + label_gap
        + specimen_card_h
        + specimen_gap
        + specimen_card_h
        + (section_gap + 26 + label_gap + italic_card_h if has_italic_card else 0)
        + (section_gap + 26 + label_gap + mono_card_h if has_mono_card else 0)
        + (section_gap + 26 + label_gap + fallback_card_h if fallback_lines else 0)
        + margin
    )

    img = Image.new("RGB", (width, total_h), (241, 245, 249))
    draw = ImageDraw.Draw(img)

    # Header banner
    draw.rectangle([0, 0, width, header_h], fill=(24, 28, 36))
    renderer.draw_mixed_text(
        draw,
        (margin, 58),
        module_name,
        weight=700,
        size=34,
        fill=(248, 250, 252),
        max_width=float(card_w),
    )
    sub_y = 98
    for line in subtitle_lines:
        draw.text((margin, sub_y), line, font=ui_meta, fill=(148, 163, 184), anchor="ls")
        sub_y += 26

    y = header_h + section_gap

    # Section 1: Weights 100-900 with baseline guide
    draw.text((margin, y + 18), "WEIGHTS 100-900  (BASELINE GUIDE)", font=ui_section, fill=(71, 85, 105), anchor="ls")
    y += 26 + label_gap
    draw.rounded_rectangle(
        [margin, y, margin + card_w, y + weights_card_h],
        radius=16,
        fill=(255, 255, 255),
        outline=(226, 232, 240),
        width=2,
    )
    row_top = y + 26
    text_x = margin + inner_pad + 132
    max_text_w = float(margin + card_w - inner_pad - text_x)
    for idx, w in enumerate(PREVIEW_WEIGHTS):
        baseline_y = row_top + idx * weight_row_h + 40
        draw.line(
            [(text_x - 8, baseline_y), (margin + card_w - inner_pad, baseline_y)],
            fill=(226, 232, 240),
            width=1,
        )
        draw.text(
            (margin + inner_pad, baseline_y),
            f"{w}  {_WEIGHT_LABELS[w]}",
            font=ui_weight,
            fill=(100, 116, 139),
            anchor="ls",
        )
        renderer.draw_mixed_text(
            draw,
            (text_x, baseline_y),
            WEIGHT_SAMPLE_TEXT,
            weight=w,
            size=30,
            fill=(15, 23, 42),
            max_width=max_text_w,
        )
    y += weights_card_h + section_gap

    # Section 2: Light & Dark specimen cards
    draw.text((margin, y + 18), "LIGHT & DARK SPECIMEN", font=ui_section, fill=(71, 85, 105), anchor="ls")
    y += 26 + label_gap
    themes = (
        ("LIGHT", (255, 255, 255), (226, 232, 240), (15, 23, 42), (71, 85, 105), (241, 245, 249)),
        ("DARK", (17, 24, 39), (51, 65, 85), (248, 250, 252), (203, 213, 225), (30, 41, 59)),
    )
    for label, bg, border, fg_primary, fg_secondary, badge_bg in themes:
        draw.rounded_rectangle(
            [margin, y, margin + card_w, y + specimen_card_h],
            radius=16,
            fill=bg,
            outline=border,
            width=2,
        )
        draw.rounded_rectangle(
            [margin + inner_pad, y + 20, margin + inner_pad + 76, y + 46],
            radius=8,
            fill=badge_bg,
        )
        draw.text(
            (margin + inner_pad + 14, y + 38),
            label,
            font=ui_badge,
            fill=fg_secondary,
            anchor="ls",
        )
        renderer.draw_mixed_text(
            draw,
            (margin + inner_pad, y + 96),
            BIG_DIGITS_SAMPLE,
            weight=600,
            size=42,
            fill=fg_primary,
            max_width=float(card_w - inner_pad * 2),
        )
        para_y = y + 138
        for line in PARAGRAPH_SAMPLE_LINES:
            renderer.draw_mixed_text(
                draw,
                (margin + inner_pad, para_y),
                line,
                weight=400,
                size=24,
                fill=fg_secondary,
                max_width=float(card_w - inner_pad * 2),
            )
            para_y += 38
        y += specimen_card_h + specimen_gap
    y -= specimen_gap

    # Optional Italic specimen card
    if has_italic_card:
        y += section_gap
        draw.text((margin, y + 18), "ITALIC SPECIMEN", font=ui_section, fill=(71, 85, 105), anchor="ls")
        y += 26 + label_gap
        draw.rounded_rectangle(
            [margin, y, margin + card_w, y + italic_card_h],
            radius=16,
            fill=(255, 255, 255),
            outline=(226, 232, 240),
            width=2,
        )
        it_renderer = LayeredFontRenderer(
            mode="hybrid-layered",
            vf_layers=italic_layers,
            fallback_fonts=fallbacks_chain,
        )
        it_renderer.draw_mixed_text(
            draw,
            (margin + inner_pad, y + 54),
            "400 Italic: The quick brown fox jumps over 0123456789 lazy dogs.",
            weight=400,
            size=26,
            fill=(15, 23, 42),
            max_width=float(card_w - inner_pad * 2),
        )
        it_renderer.draw_mixed_text(
            draw,
            (margin + inner_pad, y + 102),
            "700 Italic: Emphasized typography with true slant/italic glyphs!",
            weight=700,
            size=26,
            fill=(15, 23, 42),
            max_width=float(card_w - inner_pad * 2),
        )
        y += italic_card_h

    # Optional Monospace sample card
    if has_mono_card:
        y += section_gap
        draw.text((margin, y + 18), "MONOSPACE SAMPLE", font=ui_section, fill=(71, 85, 105), anchor="ls")
        y += 26 + label_gap
        draw.rounded_rectangle(
            [margin, y, margin + card_w, y + mono_card_h],
            radius=16,
            fill=(255, 255, 255),
            outline=(226, 232, 240),
            width=2,
        )
        mono_renderer = LayeredFontRenderer(
            mode="hybrid-layered",
            vf_layers=[mono_layer],
            fallback_fonts=fallbacks_chain,
        )
        mono_renderer.draw_mixed_text(
            draw,
            (margin + inner_pad, y + 54),
            'const mfga = (wght: 400..900) => "0O1lI != === -> {}[]";',
            weight=400,
            size=25,
            fill=(15, 23, 42),
            max_width=float(card_w - inner_pad * 2),
        )
        if mono_italic is not None:
            mono_it_renderer = LayeredFontRenderer(
                mode="hybrid-layered",
                vf_layers=[mono_italic],
                fallback_fonts=fallbacks_chain,
            )
            mono_it_renderer.draw_mixed_text(
                draw,
                (margin + inner_pad, y + 100),
                "// True Italic monospace: 0123456789 abcdefgh",
                weight=400,
                size=24,
                fill=(71, 85, 105),
                max_width=float(card_w - inner_pad * 2),
            )
        y += mono_card_h

    # Section 3: Optional CJK fallback sample
    if fallback_lines:
        y += section_gap
        draw.text(
            (margin, y + 18),
            f"CJK FALLBACK SAMPLE (+{fallback_total} codepoints)",
            font=ui_section,
            fill=(71, 85, 105),
            anchor="ls",
        )
        y += 26 + label_gap
        draw.rounded_rectangle(
            [margin, y, margin + card_w, y + fallback_card_h],
            radius=16,
            fill=(255, 255, 255),
            outline=(226, 232, 240),
            width=2,
        )
        fb_font = renderer.get_pil_font(Path(fallback_font), size=34, weight=400)
        fb_y = y + 66
        for line in fallback_lines:
            draw.text(
                (margin + inner_pad, fb_y),
                line,
                font=fb_font,
                fill=(15, 23, 42),
                anchor="ls",
            )
            fb_y += 60

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(str(out_path), format="PNG", optimize=True)
    logger.info("Generated preview image: %s (%dx%d)", out_path, width, total_h)
    return {
        "generated": True,
        "path": str(out_path),
        "filename": out_path.name,
        "width": width,
        "height": total_h,
        "mode": mode,
        "fallback_sampled": len(fallback_chars),
        "fallback_total_codepoints": fallback_total,
    }


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Render a multi-weight PNG preview image from font files."
    )
    parser.add_argument(
        "--vf",
        action="append",
        default=[],
        help="Variable font path in priority order (can be passed multiple times).",
    )
    parser.add_argument(
        "--static-dir",
        default=None,
        help="Directory holding static 100.ttf..900.ttf fonts.",
    )
    parser.add_argument(
        "--fallback",
        default=None,
        help="Optional CJK fallback font path.",
    )
    parser.add_argument(
        "--title",
        default="MFGA Font Preview",
        help="Header title drawn on the preview banner.",
    )
    parser.add_argument(
        "--out",
        default="dist/preview.png",
        help="Output PNG path.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    vf_layers = [{"path": Path(p), "filename": Path(p).name} for p in args.vf] if args.vf else None
    static_fonts: Optional[Dict[int, Path]] = None
    if args.static_dir:
        sdir = Path(args.static_dir)
        static_fonts = {w: sdir / f"{w}.ttf" for w in PREVIEW_WEIGHTS if (sdir / f"{w}.ttf").is_file()}
    if not vf_layers and not static_fonts:
        raise ValueError("Provide at least one --vf path or a --static-dir containing 100..900.ttf.")

    mode = "variable-font" if vf_layers else "static-weights"
    fb = Path(args.fallback) if args.fallback else None
    result = generate_preview_image(
        Path(args.out),
        mode=mode,
        module_name=args.title,
        inputs_summary={"cjk": "cli", "latin": "cli", "digits": "cli", "cjk_fallback": fb.name if fb else "none"},
        vf_layers=vf_layers,
        static_weight_fonts=static_fonts,
        fallback_font=fb,
    )
    return 0 if result.get("generated") else 1


if __name__ == "__main__":
    raise SystemExit(main())
