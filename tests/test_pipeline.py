#!/usr/bin/env python3
"""Offline unit and end-to-end verification tests for mfga-font-builder."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen
from fontTools.ttLib import TTFont, newTable
from fontTools.ttLib.tables import otTables
from fontTools.ttLib.tables._f_v_a_r import Axis, NamedInstance
from fontTools.ttLib.tables.TupleVariation import TupleVariation
from fontTools.varLib.instancer import instantiateVariableFont

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import build as build_cli
import check_presets
import font_ops
import font_preview
import mfga_pack


def _write_test_font(path: Path, codepoints: list[int], weight: int = 400) -> None:
    """Write a minimal valid TrueType font containing the given codepoints."""
    glyph_names = [".notdef"] + [f"uni{cp:04X}" for cp in codepoints]
    builder = FontBuilder(1000, isTTF=True)
    builder.setupGlyphOrder(glyph_names)
    builder.setupCharacterMap({cp: f"uni{cp:04X}" for cp in codepoints})
    glyphs = {}
    for name in glyph_names:
        pen = TTGlyphPen(None)
        if name != ".notdef":
            pen.moveTo((0, 0))
            pen.lineTo((0, 500))
            pen.lineTo((500, 500))
            pen.lineTo((500, 0))
            pen.closePath()
        glyphs[name] = pen.glyph()
    builder.setupGlyf(glyphs)
    builder.setupHorizontalMetrics({name: (600, 0) for name in glyph_names})
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupNameTable({"familyName": "MFGATestMain", "styleName": f"Weight {weight}"})
    builder.setupOS2(
        sTypoAscender=800,
        sTypoDescender=-200,
        sxHeight=500,
        sCapHeight=700,
        usWinAscent=800,
        usWinDescent=200,
        usWeightClass=weight,
    )
    builder.setupPost()
    builder.save(str(path))


def _write_test_vf(
    path: Path,
    codepoints: list[int],
    wght_range: tuple[float, float, float] = (100.0, 400.0, 900.0),
    instances: list[tuple[str, float]] | None = None,
    extra_axes: list[tuple[str, float, float, float]] | None = None,
    with_stat: bool = False,
    extra_axis_deltas: dict[str, tuple[int, int]] | None = None,
) -> None:
    """Write a minimal valid variable TrueType font with movable gvar deltas on wght."""
    glyph_names = [".notdef"] + [f"uni{cp:04X}" for cp in codepoints]
    builder = FontBuilder(1000, isTTF=True)
    builder.setupGlyphOrder(glyph_names)
    builder.setupCharacterMap({cp: f"uni{cp:04X}" for cp in codepoints})
    glyphs = {}
    for name in glyph_names:
        pen = TTGlyphPen(None)
        if name != ".notdef":
            pen.moveTo((100, 0))
            pen.lineTo((100, 500))
            pen.lineTo((500, 500))
            pen.lineTo((500, 0))
            pen.closePath()
        glyphs[name] = pen.glyph()
    builder.setupGlyf(glyphs)
    builder.setupHorizontalMetrics({name: (600, 0) for name in glyph_names})
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupNameTable({"familyName": "MFGATestVF", "styleName": "Regular"})
    builder.setupOS2(
        sTypoAscender=800,
        sTypoDescender=-200,
        sxHeight=500,
        sCapHeight=700,
        usWinAscent=800,
        usWinDescent=200,
        usWeightClass=400,
    )
    builder.setupPost()
    font = builder.font

    fvar = newTable("fvar")
    w_axis = Axis()
    w_axis.axisTag = "wght"
    w_axis.minValue, w_axis.defaultValue, w_axis.maxValue = (float(x) for x in wght_range)
    w_axis.flags = 0
    w_axis.axisNameID = font["name"].addName("Weight")
    fvar.axes = [w_axis]
    extra_defaults: dict[str, float] = {}
    for tag, mn, df, mx in extra_axes or []:
        ax = Axis()
        ax.axisTag = tag
        ax.minValue, ax.defaultValue, ax.maxValue = float(mn), float(df), float(mx)
        ax.flags = 0
        ax.axisNameID = font["name"].addName(tag)
        fvar.axes.append(ax)
        extra_defaults[tag] = float(df)

    fvar.instances = []
    name_id_map: dict[str, int] = {}
    for label, val in instances or []:
        nid = font["name"].addName(label)
        name_id_map[label] = nid
        ni = NamedInstance()
        ni.subfamilyNameID = nid
        ni.coordinates = {"wght": float(val), **extra_defaults}
        fvar.instances.append(ni)
    font["fvar"] = fvar

    gvar = newTable("gvar")
    gvar.version = 1
    gvar.reserved = 0
    gvar.variations = {}
    for name in glyph_names:
        if name == ".notdef":
            continue
        vars_list = [
            TupleVariation({"wght": (-1.0, -1.0, 0.0)}, [(-80, 0)] * 4 + [(0, 0)] * 4),
            TupleVariation({"wght": (0.0, 1.0, 1.0)}, [(80, 0)] * 4 + [(0, 0)] * 4),
        ]
        for tag, mn, df, mx in extra_axes or []:
            if extra_axis_deltas and tag in extra_axis_deltas:
                dx, dy = extra_axis_deltas[tag]
                if mx > df:
                    vars_list.append(TupleVariation({tag: (0.0, 1.0, 1.0)}, [(dx, dy)] * 4 + [(0, 0)] * 4))
                elif mn < df:
                    vars_list.append(TupleVariation({tag: (-1.0, -1.0, 0.0)}, [(-dx, -dy)] * 4 + [(0, 0)] * 4))
        gvar.variations[name] = vars_list
    font["gvar"] = gvar

    if with_stat and instances:
        stat = newTable("STAT")
        st = otTables.STAT()
        st.Version = 0x00010002
        st.DesignAxisRecordSize = 8
        axis_rec = otTables.AxisRecord()
        axis_rec.AxisTag = "wght"
        axis_rec.AxisNameID = w_axis.axisNameID
        axis_rec.AxisOrdering = 0
        st.DesignAxisRecord = otTables.AxisRecordArray()
        st.DesignAxisRecord.Axis = [axis_rec]
        st.DesignAxisCount = 1
        st.ElidedFallbackNameID = 2
        av_list = []
        for label, val in instances:
            av = otTables.AxisValue()
            av.Format = 1
            av.AxisIndex = 0
            av.Flags = 0
            av.ValueNameID = name_id_map[label]
            av.Value = float(val)
            av_list.append(av)
        ava = otTables.AxisValueArray()
        ava.AxisValue = av_list
        st.AxisValueArray = ava
        st.AxisValueCount = len(av_list)
        stat.table = st
        font["STAT"] = stat

    font.save(str(path))


class TestWeightMapping(unittest.TestCase):
    def test_misans_10_weight_mapping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            names = [
                "MiSans-Thin.ttf",
                "MiSans-ExtraLight.ttf",
                "MiSans-Light.ttf",
                "MiSans-Normal.ttf",
                "MiSans-Regular.ttf",
                "MiSans-Medium.ttf",
                "MiSans-Demibold.ttf",
                "MiSans-Semibold.ttf",
                "MiSans-Bold.ttf",
                "MiSans-Heavy.ttf",
            ]
            paths = []
            for n in names:
                p = d / n
                p.write_bytes(b"")
                paths.append(p)

            mapping = font_ops.pick_best_static_mapping(paths)
            self.assertEqual(mapping[100].name, "MiSans-Thin.ttf")
            self.assertEqual(mapping[200].name, "MiSans-ExtraLight.ttf")
            self.assertEqual(mapping[300].name, "MiSans-Light.ttf")
            self.assertEqual(mapping[400].name, "MiSans-Regular.ttf")
            self.assertEqual(mapping[500].name, "MiSans-Medium.ttf")
            self.assertEqual(mapping[600].name, "MiSans-Semibold.ttf")
            self.assertEqual(mapping[700].name, "MiSans-Bold.ttf")
            self.assertEqual(mapping[800].name, "MiSans-Bold.ttf")
            self.assertEqual(mapping[900].name, "MiSans-Heavy.ttf")

    def test_lxgw_wenkai_prefers_proportional_over_mono(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            names = [
                "LXGWWenKai-Light.ttf",
                "LXGWWenKai-Regular.ttf",
                "LXGWWenKai-Medium.ttf",
                "LXGWWenKaiMono-Light.ttf",
                "LXGWWenKaiMono-Regular.ttf",
                "LXGWWenKaiMono-Medium.ttf",
            ]
            paths = []
            for n in names:
                p = d / n
                p.write_bytes(b"")
                paths.append(p)

            mapping = font_ops.pick_best_static_mapping(paths)
            self.assertEqual(mapping[100].name, "LXGWWenKai-Light.ttf")
            self.assertEqual(mapping[200].name, "LXGWWenKai-Light.ttf")
            self.assertEqual(mapping[300].name, "LXGWWenKai-Light.ttf")
            self.assertEqual(mapping[400].name, "LXGWWenKai-Regular.ttf")
            for w in (500, 600, 700, 800, 900):
                self.assertEqual(mapping[w].name, "LXGWWenKai-Medium.ttf")
            for p in mapping.values():
                self.assertNotIn("Mono", p.name)


class TestMfgaPatching(unittest.TestCase):
    def test_patch_module_prop_strips_update_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "module.prop").write_text(
                "id=MFGA\nname=Make Fonts Great Again\nversion=17.1.2\n"
                "updateJson=https://example.com/update2.json\n",
                encoding="utf-8",
            )
            meta = mfga_pack.patch_module_prop(
                root, module_name="MFGA MiSans", keep_update_json=False
            )
            content = (root / "module.prop").read_text(encoding="utf-8")
            self.assertEqual(meta["name"], "MFGA MiSans")
            self.assertNotIn("updateJson", content)
            self.assertIn("name=MFGA MiSans", content)

    def test_presets_json_valid(self) -> None:
        presets = json.loads((REPO_ROOT / "presets" / "fonts.json").read_text(encoding="utf-8"))
        self.assertIn("misans", presets)
        self.assertIn("inter", presets)
        for key, item in presets.items():
            self.assertTrue(item["url"].startswith("https://"), f"Bad URL in preset {key}")

    def test_all_presets_have_display_name(self) -> None:
        presets = json.loads((REPO_ROOT / "presets" / "fonts.json").read_text(encoding="utf-8"))
        self.assertEqual(len(presets), 14)
        for key, item in presets.items():
            dn = item.get("display_name")
            self.assertIsInstance(dn, str, f"Missing display_name in preset {key}")
            self.assertTrue(dn.strip(), f"Empty display_name in preset {key}")

    def test_patch_module_prop_updates_and_appends_description(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "module.prop").write_text(
                "id=MFGA\nname=Old\ndescription=Old verbose upstream desc\nversion=1.0\n",
                encoding="utf-8",
            )
            meta = mfga_pack.patch_module_prop(
                root,
                module_name="MFGA MiSans",
                module_description="[VF] CJK: MiSans\n| Base: MFGA 1717180006",
            )
            text = (root / "module.prop").read_text(encoding="utf-8")
            self.assertEqual(meta["description"], "[VF] CJK: MiSans | Base: MFGA 1717180006")
            self.assertIn("description=[VF] CJK: MiSans | Base: MFGA 1717180006", text)
            self.assertNotIn("Old verbose upstream desc", text)

            # When description and name lines are missing, they should be appended.
            (root / "module.prop").write_text("id=MFGA\nversion=1.0\n", encoding="utf-8")
            meta2 = mfga_pack.patch_module_prop(
                root,
                module_name="MFGA Auto",
                module_description="[Static] CJK: LXGW WenKai",
            )
            text2 = (root / "module.prop").read_text(encoding="utf-8")
            self.assertEqual(meta2["name"], "MFGA Auto")
            self.assertEqual(meta2["description"], "[Static] CJK: LXGW WenKai")
            self.assertIn("name=MFGA Auto", text2)
            self.assertIn("description=[Static] CJK: LXGW WenKai", text2)

    def test_resolve_module_name_auto_and_custom(self) -> None:
        presets = json.loads((REPO_ROOT / "presets" / "fonts.json").read_text(encoding="utf-8"))
        self.assertEqual(
            build_cli.resolve_module_name(
                "Custom Name",
                cjk_label="MiSans",
                cjk_fallback_label=None,
                latin_label="MiSans",
                digits_label="MiSans",
            ),
            "Custom Name",
        )
        self.assertEqual(
            build_cli.resolve_module_name(
                "auto",
                cjk_label="MiSans",
                cjk_fallback_label=None,
                latin_label="MiSans",
                digits_label="MiSans",
            ),
            "MFGA MiSans",
        )
        self.assertEqual(
            build_cli.resolve_module_name(
                "",
                cjk_label="MiSans",
                cjk_fallback_label="MiSans L3",
                latin_label="Google Sans Flex",
                digits_label="Google Sans Flex",
            ),
            "MFGA MiSans + MiSans L3 + Google Sans Flex",
        )
        self.assertEqual(
            build_cli.resolve_module_name(
                "auto",
                cjk_label="LXGW WenKai GB",
                cjk_fallback_label=None,
                latin_label="SN Pro",
                digits_label="Maple Mono",
            ),
            "MFGA LXGW WenKai GB + SN Pro + Maple Mono",
        )
        self.assertEqual(
            build_cli.resolve_module_name(
                "auto",
                cjk_label=None,
                cjk_fallback_label=None,
                latin_label="Roboto",
                digits_label="Roboto",
            ),
            "MFGA Roboto Latin",
        )
        self.assertEqual(
            build_cli.resolve_module_name(
                "auto",
                cjk_label=None,
                cjk_fallback_label=None,
                latin_label=None,
                digits_label="Maple Mono",
            ),
            "MFGA Maple Mono Digits",
        )
        self.assertEqual(
            build_cli.format_source_label("https://example.com/fonts/My_Custom-Font.zip?v=1", presets),
            "My Custom Font",
        )
        with tempfile.TemporaryDirectory() as td:
            local_dir = Path(td)
            (local_dir / ".gitkeep").write_text("", encoding="utf-8")
            self.assertEqual(build_cli.format_source_label("local", presets, local_dir), "Local")
            (local_dir / "HarmonyOS_Sans-Regular.ttf").write_bytes(b"")
            self.assertEqual(
                build_cli.format_source_label("local", presets, local_dir),
                "HarmonyOS Sans Regular",
            )

    def test_build_module_description_formats_vf_static_and_custom(self) -> None:
        self.assertEqual(
            build_cli.build_module_description(
                build_mode="variable-font",
                cjk_label="MiSans",
                cjk_fallback_label="MiSans L3",
                latin_label="Google Sans Flex",
                digits_label="Google Sans Flex",
                mfga_version="1717180006",
            ),
            "[VF] CJK: MiSans (+MiSans L3) | Latin/Digits: Google Sans Flex | Base: MFGA 1717180006",
        )
        self.assertEqual(
            build_cli.build_module_description(
                build_mode="static-weights",
                cjk_label="LXGW WenKai GB",
                cjk_fallback_label=None,
                latin_label="SN Pro",
                digits_label="Maple Mono",
                mfga_version="1717180006",
            ),
            "[Static] CJK: LXGW WenKai GB | Latin: SN Pro | Digits: Maple Mono | Base: MFGA 1717180006",
        )
        self.assertEqual(
            build_cli.build_module_description(
                build_mode="variable-font",
                cjk_label="MiSans",
                cjk_fallback_label=None,
                latin_label="MiSans",
                digits_label="MiSans",
                mfga_version="1.0",
                custom_description="My custom\nline two",
            ),
            "My custom line two",
        )

    def test_workflow_module_name_auto_and_release_uses_resolved_name(self) -> None:
        wf_text = (REPO_ROOT / ".github" / "workflows" / "build-mfga.yml").read_text(
            encoding="utf-8"
        )
        idx = wf_text.index("module_name:")
        block = wf_text[idx : idx + 220]
        self.assertIn("required: false", block)
        self.assertIn('default: "auto"', block)
        self.assertIn("resolved_module_name", wf_text)
        self.assertIn('--title "${RELEASE_TITLE_NAME} (${TAG})"', wf_text)


class TestDownloadAndWorkflow(unittest.TestCase):
    def test_download_file_only_sends_github_token_to_api_host(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            mock_resp = MagicMock()
            mock_resp.__enter__.return_value = mock_resp
            mock_resp.__exit__.return_value = False
            mock_resp.iter_content.return_value = [b"ok"]

            with patch.dict(os.environ, {"GITHUB_TOKEN": "ghs_test_token"}, clear=False):
                os.environ.pop("GH_TOKEN", None)
                with patch.object(mfga_pack.requests, "get", return_value=mock_resp) as mock_get:
                    mfga_pack.download_file(
                        "https://github.com/googlefonts/googlesans-flex/releases/download/v6.000/GoogleSansFlex-v6.000.zip",
                        d / "gsf.zip",
                    )
                    rel_headers = mock_get.call_args.kwargs["headers"]
                    self.assertNotIn("Authorization", rel_headers)

                    mfga_pack.download_file(
                        "https://api.github.com/repos/example/repo/releases/assets/123",
                        d / "asset.zip",
                    )
                    api_headers = mock_get.call_args.kwargs["headers"]
                    self.assertEqual(api_headers.get("Authorization"), "Bearer ghs_test_token")

    def test_google_sans_flex_preset_uses_pinned_release_url(self) -> None:
        presets = json.loads((REPO_ROOT / "presets" / "fonts.json").read_text(encoding="utf-8"))
        gsf_url = presets["google-sans-flex"]["url"]
        self.assertEqual(
            gsf_url,
            "https://github.com/googlefonts/googlesans-flex/releases/download/v6.000/GoogleSansFlex-v6.000.zip",
        )
        self.assertNotIn("GRAD", gsf_url)

    def test_workflow_uses_node24_actions(self) -> None:
        wf_text = (REPO_ROOT / ".github" / "workflows" / "build-mfga.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("uses: actions/checkout@v7", wf_text)
        self.assertIn("uses: actions/setup-python@v7", wf_text)
        self.assertIn("uses: actions/upload-artifact@v7", wf_text)
        self.assertNotIn("actions/checkout@v4", wf_text)
        self.assertNotIn("actions/setup-python@v5", wf_text)
        self.assertNotIn("actions/upload-artifact@v4", wf_text)

    def test_workflow_uploads_module_zip_directly(self) -> None:
        wf_text = (REPO_ROOT / ".github" / "workflows" / "build-mfga.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("path: dist/*.zip", wf_text)
        self.assertIn("archive: false", wf_text)
        self.assertNotIn("mfga-custom-module-", wf_text)

    def test_output_zip_name_omits_mfga_version_suffix(self) -> None:
        self.assertEqual(
            build_cli.build_output_zip_name("MFGA MiSans"),
            "MFGA-MiSans.zip",
        )
        self.assertEqual(
            build_cli.build_output_zip_name("MFGA MiSans L3 + Google Sans Flex"),
            "MFGA-MiSans-L3-Google-Sans-Flex.zip",
        )

    def test_download_file_retries_on_transient_chunked_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "font.zip"

            def _flaky_chunks():
                yield b"partial"
                raise requests.exceptions.ChunkedEncodingError("IncompleteRead")

            resp1 = MagicMock()
            resp1.__enter__.return_value = resp1
            resp1.__exit__.return_value = False
            resp1.headers = {}
            resp1.iter_content.return_value = _flaky_chunks()

            resp2 = MagicMock()
            resp2.__enter__.return_value = resp2
            resp2.__exit__.return_value = False
            resp2.headers = {"Content-Length": str(len(b"complete-payload"))}
            resp2.iter_content.return_value = [b"complete-payload"]

            with patch.object(mfga_pack.requests, "get", side_effect=[resp1, resp2]) as mock_get:
                mfga_pack.download_file(
                    "https://example.com/font.zip",
                    dest,
                    max_retries=2,
                    backoff_seconds=0,
                )

            self.assertEqual(mock_get.call_count, 2)
            self.assertEqual(dest.read_bytes(), b"complete-payload")
            self.assertFalse(dest.with_name(f"{dest.name}.part").exists())

    def test_download_file_retries_on_503_and_fails_fast_on_404(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dest_503 = Path(td) / "retry503.zip"
            err_503 = requests.exceptions.HTTPError("503 Service Unavailable")
            err_503.response = MagicMock(status_code=503)

            resp_503 = MagicMock()
            resp_503.__enter__.return_value = resp_503
            resp_503.__exit__.return_value = False
            resp_503.raise_for_status.side_effect = err_503

            resp_ok = MagicMock()
            resp_ok.__enter__.return_value = resp_ok
            resp_ok.__exit__.return_value = False
            resp_ok.headers = {}
            resp_ok.iter_content.return_value = [b"ok"]

            with patch.object(
                mfga_pack.requests, "get", side_effect=[resp_503, resp_ok]
            ) as mock_get:
                mfga_pack.download_file(
                    "https://example.com/retry503.zip",
                    dest_503,
                    max_retries=2,
                    backoff_seconds=0,
                )
            self.assertEqual(mock_get.call_count, 2)
            self.assertEqual(dest_503.read_bytes(), b"ok")

            dest_404 = Path(td) / "missing404.zip"
            err_404 = requests.exceptions.HTTPError("404 Not Found")
            err_404.response = MagicMock(status_code=404)

            resp_404 = MagicMock()
            resp_404.__enter__.return_value = resp_404
            resp_404.__exit__.return_value = False
            resp_404.raise_for_status.side_effect = err_404

            with patch.object(mfga_pack.requests, "get", return_value=resp_404) as mock_get_404:
                with self.assertRaises(requests.exceptions.HTTPError):
                    mfga_pack.download_file(
                        "https://example.com/missing404.zip",
                        dest_404,
                        max_retries=2,
                        backoff_seconds=0,
                    )
            self.assertEqual(mock_get_404.call_count, 1)
            self.assertFalse(dest_404.exists())
            self.assertFalse(dest_404.with_name(f"{dest_404.name}.part").exists())

    def test_download_file_cleans_part_file_when_retries_exhausted(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "fail.zip"
            with patch.object(
                mfga_pack.requests,
                "get",
                side_effect=requests.exceptions.ConnectionError("reset"),
            ) as mock_get:
                with self.assertRaises(requests.exceptions.ConnectionError):
                    mfga_pack.download_file(
                        "https://example.com/fail.zip",
                        dest,
                        max_retries=2,
                        backoff_seconds=0,
                    )
            self.assertEqual(mock_get.call_count, 3)
            self.assertFalse(dest.exists())
            self.assertFalse(dest.with_name(f"{dest.name}.part").exists())

    def test_workflow_prefer_vf_default_true_and_passes_output_vf(self) -> None:
        wf_text = (REPO_ROOT / ".github" / "workflows" / "build-mfga.yml").read_text(
            encoding="utf-8"
        )
        # Check prefer_vf block defaults to true
        idx = wf_text.index("prefer_vf:")
        block = wf_text[idx : idx + 250]
        self.assertIn("default: true", block)
        self.assertIn("--output-vf", wf_text)

    def test_workflow_choice_inputs_and_custom_url_overrides(self) -> None:
        wf_text = (REPO_ROOT / ".github" / "workflows" / "build-mfga.yml").read_text(
            encoding="utf-8"
        )
        presets = json.loads((REPO_ROOT / "presets" / "fonts.json").read_text(encoding="utf-8"))

        # Split top-level input blocks (6-space indentation) under workflow_dispatch.inputs.
        inputs_section = wf_text.split("    inputs:\n", 1)[1].split("\npermissions:", 1)[0]
        blocks: dict[str, str] = {}
        current_key = None
        for line in inputs_section.splitlines():
            if line.startswith("      ") and not line.startswith("        ") and line.rstrip().endswith(":"):
                current_key = line.strip()[:-1]
                blocks[current_key] = line + "\n"
            elif current_key is not None:
                blocks[current_key] += line + "\n"

        for key in ("mfga_source", "cjk_source", "cjk_fallback_source", "latin_source", "digits_source", "mono_source"):
            self.assertIn(key, blocks)
            self.assertIn("type: choice", blocks[key])

        for key in (
            "custom_mfga_url",
            "custom_cjk_url",
            "custom_cjk_fallback_url",
            "custom_latin_url",
            "custom_digits_url",
            "custom_mono_url",
        ):
            self.assertIn(key, blocks)
            self.assertIn("type: string", blocks[key])
            self.assertIn(f"inputs.{key}", wf_text)

        self.assertNotIn("include_misans_l3_fallback", wf_text)
        for role, block_key in (
            ("cjk", "cjk_source"),
            ("cjk-fallback", "cjk_fallback_source"),
            ("latin", "latin_source"),
            ("digits", "digits_source"),
            ("mono", "mono_source"),
        ):
            for preset_name, item in presets.items():
                if role in item.get("roles", []):
                    self.assertIn(f"- {preset_name}", blocks[block_key])

    def test_new_vf_presets_present_and_prefer_vf(self) -> None:
        presets = json.loads((REPO_ROOT / "presets" / "fonts.json").read_text(encoding="utf-8"))

        noto_serif = presets["noto-serif-cjk-sc"]
        self.assertIs(noto_serif["prefer_vf"], True)
        self.assertEqual(noto_serif["roles"], ["cjk", "cjk-fallback"])

        for name in ("sn-pro", "geist", "maple-mono"):
            item = presets[name]
            self.assertIs(item["prefer_vf"], True)
            expected_roles = ["latin", "digits", "mono"] if name == "maple-mono" else ["latin", "digits"]
            self.assertEqual(item["roles"], expected_roles)
            self.assertIn("/releases/download/", item["url"])

    def test_presets_no_latest_download_url_and_valid_regexes(self) -> None:
        import re

        presets = json.loads((REPO_ROOT / "presets" / "fonts.json").read_text(encoding="utf-8"))
        for name, item in presets.items():
            url = item["url"]
            self.assertNotIn("/releases/latest/download/", url, f"{name} uses mutable latest/download URL")
            has_repo = bool(item.get("github_repo"))
            has_regex = bool(item.get("asset_regex"))
            self.assertEqual(has_repo, has_regex, f"{name} must specify github_repo and asset_regex together")
            if has_regex:
                pat = re.compile(item["asset_regex"])
                filename = url.rsplit("/", 1)[-1].split("?", 1)[0]
                self.assertRegex(filename, pat, f"{name} regex does not match pinned asset {filename}")

        self.assertIn("/releases/download/v3.016/", presets["roboto"]["url"])
        self.assertIn("/releases/download/v4.1/", presets["inter"]["url"])

        gsf_pat = re.compile(presets["google-sans-flex"]["asset_regex"])
        self.assertIsNone(gsf_pat.search("GoogleSansFlex-v6.000.Android.zip"))
        self.assertIsNone(gsf_pat.search("GoogleSansFlex-v6.000.figma.zip"))

    def test_resolve_github_release_asset_exact_match_and_ambiguity(self) -> None:
        def _mock_release(assets):
            resp = MagicMock()
            resp.raise_for_status.return_value = None
            resp.json.return_value = {"tag_name": "v2.0", "assets": assets}
            return resp

        with patch.dict(os.environ, {"GITHUB_TOKEN": "ghs_test_token"}, clear=False):
            os.environ.pop("GH_TOKEN", None)
            with patch.object(
                mfga_pack.requests,
                "get",
                return_value=_mock_release(
                    [
                        {
                            "name": "Font-v2.0.Android.zip",
                            "browser_download_url": "https://github.com/o/r/releases/download/v2.0/Font-v2.0.Android.zip",
                        },
                        {
                            "name": "Font-v2.0.zip",
                            "browser_download_url": "https://github.com/o/r/releases/download/v2.0/Font-v2.0.zip",
                        },
                    ]
                ),
            ) as mock_get:
                cache: dict = {}
                dl, tag, name = mfga_pack.resolve_github_release_asset(
                    "o/r", r"^Font-v[0-9.]+\.zip$", cache=cache
                )
                self.assertEqual(tag, "v2.0")
                self.assertEqual(name, "Font-v2.0.zip")
                self.assertTrue(dl.endswith("/Font-v2.0.zip"))
                self.assertEqual(mock_get.call_args.kwargs["headers"].get("Authorization"), "Bearer ghs_test_token")
                # Cached second call should not hit network
                mfga_pack.resolve_github_release_asset("o/r", r"^Font-v[0-9.]+\.zip$", cache=cache)
                self.assertEqual(mock_get.call_count, 1)

        with patch.object(mfga_pack.requests, "get", return_value=_mock_release([])):
            with self.assertRaises(ValueError):
                mfga_pack.resolve_github_release_asset("o/r", r"^Font-v[0-9.]+\.zip$")

        with patch.object(
            mfga_pack.requests,
            "get",
            return_value=_mock_release(
                [
                    {"name": "Font-a.zip", "browser_download_url": "https://example.com/a.zip"},
                    {"name": "Font-b.zip", "browser_download_url": "https://example.com/b.zip"},
                ]
            ),
        ):
            with self.assertRaises(ValueError):
                mfga_pack.resolve_github_release_asset("o/r", r"^Font-.*\.zip$")

    def test_resolve_preset_download_url_api_success_and_fallback(self) -> None:
        dynamic_preset = {
            "url": "https://github.com/o/r/releases/download/v1.0/Font-v1.0.zip",
            "github_repo": "o/r",
            "asset_regex": r"^Font-v[0-9.]+\.zip$",
        }
        with patch.object(
            mfga_pack,
            "resolve_github_release_asset",
            return_value=("https://github.com/o/r/releases/download/v2.0/Font-v2.0.zip", "v2.0", "Font-v2.0.zip"),
        ):
            url, meta = mfga_pack.resolve_preset_download_url("demo", dynamic_preset)
            self.assertEqual(meta["strategy"], "github-latest")
            self.assertEqual(meta["tag"], "v2.0")
            self.assertTrue(url.endswith("/Font-v2.0.zip"))

        with patch.object(
            mfga_pack,
            "resolve_github_release_asset",
            side_effect=requests.exceptions.HTTPError("403 rate limit"),
        ):
            url, meta = mfga_pack.resolve_preset_download_url("demo", dynamic_preset)
            self.assertEqual(meta["strategy"], "pinned-fallback")
            self.assertEqual(url, dynamic_preset["url"])
            self.assertIn("403", str(meta["error"]))

        direct_preset = {"url": "https://example.com/MiSans.zip"}
        with patch.object(mfga_pack, "resolve_github_release_asset") as mock_api:
            url, meta = mfga_pack.resolve_preset_download_url("misans", direct_preset)
            self.assertEqual(meta["strategy"], "direct")
            self.assertEqual(url, direct_preset["url"])
            mock_api.assert_not_called()

    def test_resolve_font_source_path_falls_back_when_latest_download_fails(self) -> None:
        presets = {
            "demo": {
                "url": "https://github.com/o/r/releases/download/v1.0/Font-v1.0.zip",
                "github_repo": "o/r",
                "asset_regex": r"^Font-v[0-9.]+\.zip$",
                "prefer_vf": True,
            }
        }
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            log: dict = {}

            def _fake_download(url: str, dest: Path) -> Path:
                if "v2.0" in url:
                    raise requests.exceptions.HTTPError("404 Not Found")
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"PK\x03\x04")
                return dest

            with patch.object(
                build_cli,
                "resolve_preset_download_url",
                return_value=(
                    "https://github.com/o/r/releases/download/v2.0/Font-v2.0.zip",
                    {
                        "strategy": "github-latest",
                        "repo": "o/r",
                        "tag": "v2.0",
                        "asset": "Font-v2.0.zip",
                        "url": "https://github.com/o/r/releases/download/v2.0/Font-v2.0.zip",
                        "fallback_url": presets["demo"]["url"],
                    },
                ),
            ), patch.object(build_cli, "download_file", side_effect=_fake_download):
                path, vf_hint = build_cli.resolve_font_source_path(
                    "latin",
                    "demo",
                    presets,
                    work_dir,
                    resolution_log=log,
                )

            self.assertTrue(vf_hint)
            self.assertIsNotNone(path)
            self.assertEqual(path.read_bytes(), b"PK\x03\x04")
            self.assertEqual(log["latin"]["strategy"], "pinned-fallback-after-download-error")
            self.assertEqual(log["latin"]["url"], presets["demo"]["url"])

    def test_check_presets_probe_magic_and_range_fallback(self) -> None:
        def _mk_resp(status_code: int, body: bytes = b""):
            r = MagicMock()
            r.__enter__.return_value = r
            r.__exit__.return_value = False
            r.status_code = status_code
            r.iter_content.return_value = [body] if body else []
            return r

        with patch.dict(os.environ, {"GITHUB_TOKEN": "ghs_test_token"}, clear=False):
            os.environ.pop("GH_TOKEN", None)
            with patch.object(
                check_presets.requests, "get", return_value=_mk_resp(206, b"PK\x03\x04")
            ) as mock_get:
                res = check_presets.probe_url("https://github.com/o/r/releases/download/v1/a.zip")
                self.assertTrue(res["ok"])
                self.assertEqual(res["kind"], "zip")
                self.assertNotIn("Authorization", mock_get.call_args.kwargs["headers"])

            with patch.object(
                check_presets.requests, "get", return_value=_mk_resp(206, b"\x00\x01\x00\x00")
            ):
                res = check_presets.probe_url("https://raw.githubusercontent.com/o/r/main/a.ttf")
                self.assertTrue(res["ok"])
                self.assertEqual(res["kind"], "font")

            with patch.object(
                check_presets.requests, "get", return_value=_mk_resp(200, b"<!DO")
            ):
                res = check_presets.probe_url("https://example.com/a.zip")
                self.assertFalse(res["ok"])
                self.assertEqual(res["kind"], "invalid-zip")

            head_ok = MagicMock(status_code=200)
            with patch.object(
                check_presets.requests, "get", return_value=_mk_resp(405)
            ), patch.object(check_presets.requests, "head", return_value=head_ok) as mock_head:
                res = check_presets.probe_url("https://example.com/a.zip")
                self.assertTrue(res["ok"])
                self.assertEqual(res["method"], "HEAD")
                self.assertNotIn("Authorization", mock_head.call_args.kwargs["headers"])

        with tempfile.TemporaryDirectory() as td:
            pfile = Path(td) / "presets.json"
            pfile.write_text(
                json.dumps(
                    {
                        "upd": {
                            "url": "https://github.com/o/r/releases/download/v1/f-v1.zip",
                            "github_repo": "o/r",
                            "asset_regex": r"^f-v[0-9]+\.zip$",
                        },
                        "direct": {
                            "url": "https://example.com/d.ttf",
                        },
                    }
                ),
                encoding="utf-8",
            )
            with patch.object(
                check_presets,
                "probe_url",
                return_value={"ok": True, "status": 206, "kind": "zip", "error": None},
            ), patch.object(
                check_presets,
                "resolve_github_release_asset",
                return_value=("https://github.com/o/r/releases/download/v2/f-v2.zip", "v2", "f-v2.zip"),
            ):
                rows, all_ok = check_presets.check_all_presets(pfile, check_mfga=False)
                self.assertTrue(all_ok)
                self.assertIn("update available: v2", rows[0]["note"])

            with patch.object(
                check_presets,
                "probe_url",
                return_value={"ok": False, "status": 404, "kind": "http-error", "error": "HTTP 404"},
            ), patch.object(
                check_presets,
                "resolve_github_release_asset",
                side_effect=ValueError("no match"),
            ):
                rows, all_ok = check_presets.check_all_presets(pfile, check_mfga=False)
                self.assertFalse(all_ok)
                self.assertEqual(rows[0]["latest"], "resolve-error")

    def test_check_presets_workflow_valid_and_node24(self) -> None:
        wf_text = (REPO_ROOT / ".github" / "workflows" / "check-presets.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("schedule:", wf_text)
        self.assertIn("workflow_dispatch:", wf_text)
        self.assertIn("contents: read", wf_text)
        self.assertIn("uses: actions/checkout@v7", wf_text)
        self.assertIn("uses: actions/setup-python@v7", wf_text)
        self.assertIn("scripts/check_presets.py", wf_text)


class TestFontPreview(unittest.TestCase):
    def test_preview_static_weights_with_fallback_generates_valid_png(self) -> None:
        from PIL import Image

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            static_fonts = {}
            for w in font_ops.TARGET_WEIGHTS:
                p = d / f"{w}.ttf"
                _write_test_font(p, [0x4E00, 0x4E2D, 0x41, 0x61, 0x30], w)
                static_fonts[w] = p
            fb = d / "CustomCJK-Fallback.ttf"
            _write_test_font(fb, [0x20000, 0x20001], 400)
            out_png = d / "preview.png"

            rep = font_preview.generate_preview_image(
                out_png,
                mode="static-weights",
                module_name="MFGA Static Test",
                inputs_summary={"cjk": "test", "latin": "follow-cjk", "digits": "follow-latin", "cjk_fallback": "l3"},
                static_weight_fonts=static_fonts,
                fallback_font=fb,
            )
            self.assertTrue(rep["generated"])
            self.assertEqual(rep["fallback_sampled"], 2)
            self.assertEqual(rep["fallback_total_codepoints"], 2)
            raw = out_png.read_bytes()
            self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"))
            with Image.open(out_png) as im:
                self.assertEqual(im.width, 1440)
                self.assertGreater(im.height, 600)
                self.assertGreater(len(im.getcolors(maxcolors=256) or [1, 2]), 1)

    def test_preview_variable_font_with_avar_and_layer_routing(self) -> None:
        from PIL import Image

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            lat_vf = d / "CustomLatin-VF.ttf"
            cjk_vf = d / "CustomCJK-VF.ttf"
            _write_test_vf(lat_vf, [0x41, 0x30], wght_range=(100.0, 400.0, 900.0))
            _write_test_vf(
                cjk_vf,
                [0x6C38],
                wght_range=(150.0, 330.0, 700.0),
                instances=TestTrueVariableFontMode._MISANS_INSTANCES,
                with_stat=True,
            )
            with TTFont(str(cjk_vf)) as f:
                remap = font_ops.normalize_vf_wght_axis(f)
                self.assertTrue(remap["remapped"])
                f.save(str(cjk_vf))

            vf_layers = [
                {"role": "latin", "filename": lat_vf.name, "path": lat_vf, "min_wght": 100.0, "max_wght": 900.0},
                {"role": "cjk", "filename": cjk_vf.name, "path": cjk_vf, "min_wght": 100.0, "max_wght": 900.0},
            ]
            renderer = font_preview.LayeredFontRenderer(mode="variable-font", vf_layers=vf_layers)
            runs = renderer.split_runs("永A0", 400)
            self.assertEqual(runs, [(cjk_vf, "永"), (lat_vf, "A0")])

            out_png = d / "preview_vf.png"
            rep = font_preview.generate_preview_image(
                out_png,
                mode="variable-font",
                module_name="MFGA VF Test",
                inputs_summary={"cjk": "misans", "latin": "gsf", "digits": "follow-latin"},
                vf_layers=vf_layers,
            )
            self.assertTrue(rep["generated"])
            with Image.open(out_png) as im:
                self.assertEqual(im.width, 1440)
                self.assertGreater(im.height, 600)
                self.assertGreater(len(im.getcolors(maxcolors=256) or [1, 2]), 1)

    def test_extract_fallback_sample_chars_evenly_samples_cjk(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fb = Path(td) / "fb.ttf"
            cps = list(range(0x4E00, 0x4E00 + 60))
            _write_test_font(fb, cps, 400)
            sample, total = font_preview.extract_fallback_sample_chars(fb, max_chars=24)
            chars = sample.split(" ")
            self.assertEqual(total, 60)
            self.assertEqual(len(chars), 24)
            self.assertEqual(ord(chars[0]), 0x4E00)
            self.assertEqual(ord(chars[-1]), 0x4E00 + 59)

    def test_workflow_uploads_preview_separately_without_nesting_zip(self) -> None:
        wf_text = (REPO_ROOT / ".github" / "workflows" / "build-mfga.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("path: dist/*.zip", wf_text)
        self.assertIn("name: preview.png", wf_text)
        self.assertIn("path: dist/preview.png", wf_text)
        self.assertGreaterEqual(wf_text.count("archive: false"), 2)
        self.assertIn("dist/preview.png", wf_text)
        self.assertIn("![Font Preview]", wf_text)


def _write_test_otf(path: Path, codepoints: list[int], weight: int = 400) -> None:
    """Write a minimal valid CFF OpenType (.otf) font containing the given codepoints."""
    from fontTools.pens.t2CharStringPen import T2CharStringPen

    glyph_names = [".notdef"] + [f"uni{cp:04X}" for cp in codepoints]
    builder = FontBuilder(1000, isTTF=False)
    builder.setupGlyphOrder(glyph_names)
    builder.setupCharacterMap({cp: f"uni{cp:04X}" for cp in codepoints})
    charstrings = {}
    for name in glyph_names:
        pen = T2CharStringPen(600, None)
        if name != ".notdef":
            pen.moveTo((0, 0))
            pen.lineTo((0, 500))
            pen.lineTo((500, 500))
            pen.lineTo((500, 0))
            pen.closePath()
        charstrings[name] = pen.getCharString()
    builder.setupCFF(f"TestOTF-{weight}", {}, charstrings, {})
    builder.setupHorizontalMetrics({name: (600, 0) for name in glyph_names})
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupNameTable({"familyName": "TestOTF", "styleName": f"W{weight}"})
    builder.setupOS2(usWeightClass=weight)
    builder.setupPost()
    builder.font.save(str(path))


class TestHybridLayeredMode(unittest.TestCase):
    def _make_base_mfga_zip(self, zip_path: Path, work_root: Path) -> Path:
        src = work_root / "mfga_src"
        (src / "system" / "fonts").mkdir(parents=True)
        for w in (200, 400, 700):
            (src / "system" / "fonts" / f"{w}.ttf").write_bytes(b"static")
        (src / "module.prop").write_text(
            "id=MFGA\nname=Old\ndescription=Old\nversion=17.1\nupdateJson=https://example.com/u.json\n",
            encoding="utf-8",
        )
        (src / "fonts.xml").write_text(
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<familyset version="23">\n'
            "    <family>\n"
            + "".join(f'        <font weight="{w}" style="normal">{w}.ttf</font>\n' for w in font_ops.TARGET_WEIGHTS)
            + "    </family>\n"
            '    <family lang="zh-Hans">\n'
            + "".join(f'        <font weight="{w}" style="normal">{w}.ttf</font>\n' for w in font_ops.TARGET_WEIGHTS)
            + "    </family>\n"
            "</familyset>\n",
            encoding="utf-8",
        )
        with zipfile.ZipFile(zip_path, "w") as zf:
            for fp in src.rglob("*"):
                if fp.is_file():
                    zf.write(fp, fp.relative_to(src).as_posix())
        return zip_path

    def test_hybrid_static_3weight_cjk_with_vf_latin_deduplicates_and_packs(self) -> None:
        from PIL import Image

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            cjk_dir = d / "cjk"
            cjk_dir.mkdir()
            _write_test_font(cjk_dir / "WenKai-Light.ttf", [0x4E00, 0x6C38, 0x41, 0x30], 300)
            _write_test_font(cjk_dir / "WenKai-Regular.ttf", [0x4E00, 0x6C38, 0x41, 0x30], 400)
            _write_test_font(cjk_dir / "WenKai-Medium.ttf", [0x4E00, 0x6C38, 0x41, 0x30], 500)

            lat_vf = d / "SNPro-VF.ttf"
            _write_test_vf(lat_vf, [0x41, 0x61, 0x30], wght_range=(200.0, 400.0, 900.0))

            fb_src = d / "Fallback.ttf"
            _write_test_font(fb_src, [0x4E00, 0x41, 0x20000], 400)

            cjk_spec, _ = font_ops.resolve_role_layer("cjk", cjk_dir, d / "work")
            lat_spec, _ = font_ops.resolve_role_layer("latin", lat_vf, d / "work")
            self.assertEqual(cjk_spec["kind"], "static")
            self.assertEqual(lat_spec["kind"], "vf")

            layers, report = font_ops.build_layered_fonts(
                d / "built",
                cjk_layer=cjk_spec,
                latin_layer=lat_spec,
                digits_layer=lat_spec,
            )
            self.assertEqual(report["mode"], "hybrid-layered")
            self.assertEqual(len(layers), 2)
            self.assertEqual(layers[0]["kind"], "vf")
            self.assertEqual(layers[1]["kind"], "static")
            self.assertEqual(len(layers[1]["files"]), 3)
            self.assertEqual(
                sorted(f["filename"] for f in layers[1]["files"]),
                ["CustomCJK-300.ttf", "CustomCJK-400.ttf", "CustomCJK-500.ttf"],
            )

            fb_out = d / "built" / "CustomCJK-Fallback.ttf"
            fb_rep = font_ops.build_cjk_fallback_font(
                fb_src,
                main_weight_fonts=dict(layers[1]["weight_paths"]),
                out_path=fb_out,
                extra_covered_fonts=[Path(layers[0]["path"])],
            )
            self.assertTrue(fb_rep["generated"])
            self.assertEqual(fb_rep["missing_codepoints"], 1)

            mfga_zip = self._make_base_mfga_zip(d / "mfga.zip", d)
            out_zip = d / "out.zip"
            pack = mfga_pack.inject_layered_fonts_and_pack(
                mfga_zip=mfga_zip,
                layers=layers,
                output_zip=out_zip,
                work_dir=d / "pack_work",
                module_name="MFGA Hybrid Test",
                fallback_font=fb_out,
                replace_cjk=True,
                module_description="[Hybrid VF+Static] test",
            )
            self.assertEqual(len(pack["installed_files"]), 4)
            self.assertEqual(len(pack["installed_vf_files"]), 1)
            with zipfile.ZipFile(out_zip) as zf:
                names = set(zf.namelist())
                self.assertIn("system/fonts/CustomLatin-VF.ttf", names)
                for w in (300, 400, 500):
                    self.assertIn(f"system/fonts/CustomCJK-{w}.ttf", names)
                for w in (200, 400, 700):
                    self.assertNotIn(f"system/fonts/{w}.ttf", names)
                self.assertIn("system/fonts/CustomCJK-Fallback.ttf", names)
                xml_text = zf.read("fonts.xml").decode("utf-8")

            root = ET.fromstring(xml_text)
            fams = root.findall("family")
            # Untitled Latin VF -> Untitled CJK static -> zh-Hans CJK static -> Fallback
            self.assertEqual(fams[0].find("font").text.strip().splitlines()[0].strip(), "CustomLatin-VF.ttf")
            self.assertIsNotNone(fams[0].find("font/axis[@tag='wght']"))
            self.assertEqual(fams[1].find("font").text.strip(), "CustomCJK-300.ttf")
            self.assertIsNone(fams[1].find("font/axis"))
            zh_fam = [f for f in fams if f.get("lang") == "zh-Hans"][0]
            self.assertEqual(zh_fam.find("font").text.strip(), "CustomCJK-300.ttf")
            self.assertEqual(fams[-1].find("font").text.strip(), "CustomCJK-Fallback.ttf")

            preview_png = d / "preview.png"
            prev_rep = font_preview.generate_preview_image(
                preview_png,
                mode="hybrid-layered",
                module_name="MFGA Hybrid Test",
                inputs_summary={"cjk": "wenkai", "latin": "sn-pro", "digits": "follow-latin"},
                vf_layers=layers,
                fallback_font=fb_out,
            )
            self.assertTrue(prev_rep["generated"])
            with Image.open(preview_png) as im:
                self.assertEqual(im.width, 1440)
                self.assertGreater(len(im.getcolors(maxcolors=256) or [1, 2]), 1)

    def test_hybrid_otf_cff_cjk_with_ttf_vf_latin_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            cjk_dir = d / "cjk_otf"
            cjk_dir.mkdir()
            _write_test_otf(cjk_dir / "SourceHan-Regular.otf", [0x4E00, 0x41], 400)
            _write_test_otf(cjk_dir / "SourceHan-Bold.otf", [0x4E00, 0x41], 700)

            lat_vf = d / "Geist-VF.ttf"
            _write_test_vf(lat_vf, [0x41, 0x30], wght_range=(100.0, 400.0, 900.0))

            cjk_spec, _ = font_ops.resolve_role_layer("cjk", cjk_dir, d / "work")
            lat_spec, _ = font_ops.resolve_role_layer("latin", lat_vf, d / "work")
            layers, report = font_ops.build_layered_fonts(
                d / "built",
                cjk_layer=cjk_spec,
                latin_layer=lat_spec,
                digits_layer=lat_spec,
            )
            self.assertEqual(report["mode"], "hybrid-layered")
            cjk_files = sorted(f["filename"] for f in layers[1]["files"])
            self.assertEqual(cjk_files, ["CustomCJK-400.otf", "CustomCJK-700.otf"])
            with TTFont(str(layers[1]["files"][0]["path"]), lazy=True) as cf:
                self.assertIn("CFF ", cf)
                self.assertNotIn(0x41, cf.getBestCmap())
                self.assertIn(0x4E00, cf.getBestCmap())

    def test_static_layered_all_static_deduplicates_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            cjk_dir = d / "wenkai"
            cjk_dir.mkdir()
            _write_test_font(cjk_dir / "WenKai-Light.ttf", [0x4E00, 0x41, 0x30], 300)
            _write_test_font(cjk_dir / "WenKai-Regular.ttf", [0x4E00, 0x41, 0x30], 400)
            _write_test_font(cjk_dir / "WenKai-Medium.ttf", [0x4E00, 0x41, 0x30], 500)

            spec, _ = font_ops.resolve_role_layer("cjk", cjk_dir, d / "work")
            layers, report = font_ops.build_layered_fonts(
                d / "built",
                cjk_layer=spec,
                latin_layer=spec,
                digits_layer=spec,
            )
            self.assertEqual(report["mode"], "static-layered")
            self.assertEqual(len(layers), 1)
            self.assertEqual(
                sorted(f["filename"] for f in layers[0]["files"]),
                ["CustomMain-300.ttf", "CustomMain-400.ttf", "CustomMain-500.ttf"],
            )
            mfga_zip = self._make_base_mfga_zip(d / "mfga.zip", d)
            out_zip = d / "out.zip"
            mfga_pack.inject_layered_fonts_and_pack(
                mfga_zip=mfga_zip,
                layers=layers,
                output_zip=out_zip,
                work_dir=d / "pack_work",
                module_name="MFGA WenKai",
                replace_cjk=True,
            )
            with zipfile.ZipFile(out_zip) as zf:
                xml_text = zf.read("fonts.xml").decode("utf-8")
            root = ET.fromstring(xml_text)
            fonts = root.findall("family")[0].findall("font")
            self.assertEqual([f.get("weight") for f in fonts], [str(w) for w in font_ops.TARGET_WEIGHTS])
            self.assertEqual(
                set(f.text.strip() for f in fonts),
                {"CustomMain-300.ttf", "CustomMain-400.ttf", "CustomMain-500.ttf"},
            )

    def test_build_module_description_hybrid_and_static_layered(self) -> None:
        self.assertTrue(
            build_cli.build_module_description(
                build_mode="hybrid-layered",
                cjk_label="LXGW WenKai",
                cjk_fallback_label=None,
                latin_label="SN Pro",
                digits_label="SN Pro",
                mfga_version="1717180006",
            ).startswith("[Hybrid VF+Static] ")
        )
        self.assertTrue(
            build_cli.build_module_description(
                build_mode="static-layered",
                cjk_label="LXGW WenKai",
                cjk_fallback_label=None,
                latin_label="LXGW WenKai",
                digits_label="LXGW WenKai",
                mfga_version="1717180006",
            ).startswith("[Static-Layered] ")
        )


class TestCustomVfAxes(unittest.TestCase):
    def test_parse_vf_axes_spec_and_role_scoped(self) -> None:
        self.assertEqual(font_ops.parse_vf_axes_spec(""), {})
        self.assertEqual(
            font_ops.parse_vf_axes_spec("ROND=100, opsz=18.5"),
            {"ROND": 100.0, "opsz": 18.5},
        )
        g, r = font_ops.parse_role_vf_axes("GRAD=10, latin:ROND=100,opsz=20; digits:ROND=0")
        self.assertEqual(g, {"GRAD": 10.0})
        self.assertEqual(r, {"latin": {"ROND": 100.0, "opsz": 20.0}, "digits": {"ROND": 0.0}})

        for bad in ("wght=500", "ROND", "TOOLONGTAG=1", "ROND=nan", "ROND=inf"):
            with self.assertRaises(ValueError, msg=bad):
                font_ops.parse_vf_axes_spec(bad)
        with self.assertRaises(ValueError):
            font_ops.parse_role_vf_axes("emoji:ROND=100")

    def test_prepare_single_vf_applies_custom_axes_clamps_and_ignores_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            src = d / "Flex-VF.ttf"
            _write_test_vf(
                src,
                [0x41, 0x30],
                extra_axes=[("ROND", 0.0, 0.0, 100.0), ("opsz", 8.0, 18.0, 144.0)],
                extra_axis_deltas={"ROND": (0, 60)},
            )
            dst_def = d / "default.ttf"
            dst_rnd = d / "rounded.ttf"
            font_ops.prepare_single_vf(src, dst_def)
            rep = font_ops.prepare_single_vf(
                src, dst_rnd, custom_axes={"ROND": 150.0, "opsz": 24.0, "FOOB": 1.0}
            )
            self.assertEqual(rep["custom_axes_applied"], {"ROND": 100.0, "opsz": 24.0})
            self.assertEqual(rep["custom_axes_ignored"], ["FOOB"])
            with TTFont(str(dst_def)) as f0, TTFont(str(dst_rnd)) as f1:
                self.assertEqual([a.axisTag for a in f1["fvar"].axes], ["wght"])
                gn = f0.getBestCmap()[0x41]
                c0 = list(instantiateVariableFont(f0, {"wght": 400.0}, inplace=False)["glyf"][gn].getCoordinates(f0["glyf"])[0])
                c1 = list(instantiateVariableFont(f1, {"wght": 400.0}, inplace=False)["glyf"][gn].getCoordinates(f1["glyf"])[0])
                self.assertNotEqual(c0, c1)
                self.assertEqual(max(abs(b[1] - a[1]) for a, b in zip(c0, c1)), 60)

    def test_same_vf_source_with_different_role_axes_splits_layers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            src = d / "Flex-VF.ttf"
            _write_test_vf(
                src,
                [0x41, 0x30],
                extra_axes=[("ROND", 0.0, 0.0, 100.0)],
                extra_axis_deltas={"ROND": (0, 50)},
            )
            lat_spec, _ = font_ops.resolve_role_layer("latin", src, d / "work", custom_axes={"ROND": 100.0})
            dig_spec, _ = font_ops.resolve_role_layer("digits", src, d / "work", custom_axes={"ROND": 0.0})
            layers, _rep = font_ops.build_layered_fonts(
                d / "out",
                cjk_layer=None,
                latin_layer=lat_spec,
                digits_layer=dig_spec,
            )
            self.assertEqual([l["filename"] for l in layers], ["CustomDigits-VF.ttf", "CustomLatin-VF.ttf"])
            with TTFont(str(layers[0]["path"])) as fd, TTFont(str(layers[1]["path"])) as fl:
                id0 = instantiateVariableFont(fd, {"wght": 400.0}, inplace=False)
                il1 = instantiateVariableFont(fl, {"wght": 400.0}, inplace=False)
                # Verify coordinate deltas differ (use '0' in digits vs 'A' in latin, same base shape)
                c_dig = list(id0["glyf"][id0.getBestCmap()[0x30]].getCoordinates(id0["glyf"])[0])
                c_lat = list(il1["glyf"][il1.getBestCmap()[0x41]].getCoordinates(il1["glyf"])[0])
                self.assertEqual(max(b[1] - a[1] for a, b in zip(c_dig, c_lat)), 50)

    def test_instantiate_vf_weights_honors_custom_axes_in_static_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            src = d / "Flex-VF.ttf"
            _write_test_vf(
                src,
                [0x41],
                extra_axes=[("ROND", 0.0, 0.0, 100.0)],
                extra_axis_deltas={"ROND": (0, 40)},
            )
            m0 = font_ops.instantiate_vf_weights(src, d / "def")
            m1 = font_ops.instantiate_vf_weights(src, d / "rnd", custom_axes={"ROND": 100.0})
            with TTFont(str(m0[400])) as f0, TTFont(str(m1[400])) as f1:
                gn = f0.getBestCmap()[0x41]
                c0 = list(f0["glyf"][gn].getCoordinates(f0["glyf"])[0])
                c1 = list(f1["glyf"][gn].getCoordinates(f1["glyf"])[0])
                self.assertEqual(max(b[1] - a[1] for a, b in zip(c0, c1)), 40)

    def test_workflow_vf_axes_input_and_description_summary(self) -> None:
        wf_text = (REPO_ROOT / ".github" / "workflows" / "build-mfga.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("vf_axes:", wf_text)
        self.assertIn("--vf-axes", wf_text)
        desc = build_cli.build_module_description(
            build_mode="variable-font",
            cjk_label="MiSans",
            cjk_fallback_label=None,
            latin_label="Google Sans Flex",
            digits_label="Google Sans Flex",
            mfga_version="1717180006",
            axes_summary="ROND=100",
        )
        self.assertEqual(
            desc,
            "[VF] CJK: MiSans | Latin/Digits: Google Sans Flex | Axes: ROND=100 | Base: MFGA 1717180006",
        )
        self.assertEqual(
            build_cli.format_applied_axes_summary({"latin": {"ROND": 100.0}, "digits": {"ROND": 0.0}}),
            "latin:ROND=100, digits:ROND=0",
        )
        self.assertEqual(
            build_cli.format_applied_axes_summary({"latin": {"ROND": 100.0}, "digits": {"ROND": 100.0}}),
            "ROND=100",
        )


class TestMetricsAndScaling(unittest.TestCase):
    def test_parse_metrics_adjust_and_validation(self) -> None:
        self.assertEqual(font_ops.parse_metrics_adjust_spec(""), {})
        self.assertEqual(
            font_ops.parse_metrics_adjust_spec("latin_scale=0.95, digits_scale=auto; latin_y=-2%, digits_y_offset=3.5"),
            {
                "latin_scale": 0.95,
                "digits_scale": "auto",
                "latin_y_offset": -2.0,
                "digits_y_offset": 3.5,
            },
        )
        for bad in ("latin_scale=0.3", "latin_scale=2.5", "latin_y=30", "latin_y=-30%", "foo=1", "latin_scale"):
            with self.assertRaises(ValueError, msg=bad):
                font_ops.parse_metrics_adjust_spec(bad)

    def test_layered_scale_via_upem_and_vertical_metrics_alignment(self) -> None:
        from PIL import Image

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            cjk = d / "CJK-VF.ttf"
            lat = d / "Latin-VF.ttf"
            _write_test_vf(cjk, [0x4E00, 0x6C38, 0x41, 0x30])
            _write_test_vf(lat, [0x41, 0x30])

            # Give CJK taller vertical metrics and Latin UPM=2000 + a dummy MVAR table
            with TTFont(str(cjk)) as cf:
                cf["hhea"].ascent = 950
                cf["hhea"].descent = -250
                cf["hhea"].lineGap = 40
                cf["OS/2"].sTypoAscender = 950
                cf["OS/2"].sTypoDescender = -250
                cf["OS/2"].sTypoLineGap = 40
                cf["OS/2"].usWinAscent = 1000
                cf["OS/2"].usWinDescent = 300
                cf.save(str(cjk))

            with TTFont(str(lat)) as lf:
                from fontTools.ttLib.scaleUpem import scale_upem

                scale_upem(lf, 2000)
                lf["hhea"].ascent = 1400
                lf["hhea"].descent = -400
                lf["MVAR"] = newTable("MVAR")
                lf["MVAR"].table = otTables.MVAR()
                lf["MVAR"].table.Version = 0x00010000
                lf["MVAR"].table.Reserved = 0
                lf["MVAR"].table.ValueRecordSize = 8
                lf["MVAR"].table.ValueRecordCount = 0
                lf["MVAR"].table.VarStore = None
                lf["MVAR"].table.ValueRecord = []
                lf.save(str(lat))

            cjk_spec, _ = font_ops.resolve_role_layer("cjk", cjk, d / "work")
            lat_spec, _ = font_ops.resolve_role_layer("latin", lat, d / "work")
            lat_spec = {**lat_spec, "scale": 0.9}

            layers, _rep = font_ops.build_layered_fonts(
                d / "out",
                cjk_layer=cjk_spec,
                latin_layer=lat_spec,
                digits_layer=lat_spec,
                align_metrics=True,
            )
            lat_out = Path(layers[0]["path"])
            with TTFont(str(lat_out)) as lf_out:
                self.assertEqual(lf_out["head"].unitsPerEm, round(2000 / 0.9))
                self.assertNotIn("MVAR", lf_out)
                upem = lf_out["head"].unitsPerEm
                self.assertAlmostEqual(lf_out["hhea"].ascent / upem, 0.95, places=3)
                self.assertAlmostEqual(lf_out["hhea"].descent / upem, -0.25, places=3)
                self.assertAlmostEqual(lf_out["OS/2"].usWinAscent / upem, 1.0, places=3)
                self.assertAlmostEqual(lf_out["OS/2"].usWinDescent / upem, 0.3, places=3)

            preview_png = d / "preview_metrics.png"
            prev = font_preview.generate_preview_image(
                preview_png,
                mode="variable-font",
                module_name="MFGA Metrics Test",
                inputs_summary={"cjk": "cjk", "latin": "lat", "digits": "follow-latin", "metrics": "latin=0.9"},
                vf_layers=layers,
            )
            self.assertTrue(prev["generated"])
            with Image.open(preview_png) as im:
                self.assertEqual(im.width, 1440)

    def test_auto_scale_matches_cjk_cap_height_and_clamps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            cjk = d / "cjk.ttf"
            lat = d / "lat.ttf"
            extreme = d / "extreme.ttf"
            _write_test_font(cjk, [0x4E00, 0x48], 400)
            _write_test_font(lat, [0x48], 400)
            _write_test_font(extreme, [0x48], 400)
            with TTFont(str(cjk)) as f:
                f["OS/2"].sCapHeight = 700
                f.save(str(cjk))
            with TTFont(str(lat)) as f:
                f["OS/2"].sCapHeight = 770
                f.save(str(lat))
            with TTFont(str(extreme)) as f:
                f["OS/2"].sCapHeight = 980
                f.save(str(extreme))

            self.assertAlmostEqual(font_ops.compute_auto_scale_factor(cjk, lat), 700 / 770, places=3)
            self.assertEqual(font_ops.compute_auto_scale_factor(cjk, extreme), 0.85)

    def test_vertical_y_offset_shifts_ttf_vf_and_cff_otf(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            vf_p = d / "Lat-VF.ttf"
            vf_out = d / "Lat-VF-shifted.ttf"
            _write_test_vf(vf_p, [0x41])
            font_ops.prepare_single_vf(vf_p, vf_out, y_offset_pct=-5.0)
            with TTFont(str(vf_p)) as f0, TTFont(str(vf_out)) as f1:
                i0 = instantiateVariableFont(f0, {"wght": 400.0}, inplace=False)
                i1 = instantiateVariableFont(f1, {"wght": 400.0}, inplace=False)
                gn = i0.getBestCmap()[0x41]
                y0 = [pt[1] for pt in i0["glyf"][gn].getCoordinates(i0["glyf"])[0]]
                y1 = [pt[1] for pt in i1["glyf"][gn].getCoordinates(i1["glyf"])[0]]
                self.assertEqual(max(b - a for a, b in zip(y0, y1)), -50)

            otf_p = d / "Lat.otf"
            _write_test_otf(otf_p, [0x41], 400)
            with TTFont(str(otf_p)) as cf:
                dy = font_ops.shift_font_vertical(cf, 4.0)
                self.assertEqual(dy, 40)
                shifted_p = d / "Lat-shifted.otf"
                cf.save(str(shifted_p))
            with TTFont(str(shifted_p)) as cf2:
                from fontTools.pens.boundsPen import BoundsPen

                bp = BoundsPen(cf2.getGlyphSet())
                cf2.getGlyphSet()["uni0041"].draw(bp)
                self.assertEqual((bp.bounds[1], bp.bounds[3]), (40, 540))

    def test_static_merge_honors_scale_and_workflow_has_18_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            cjk = d / "cjk400.ttf"
            lat = d / "lat400.ttf"
            _write_test_font(cjk, [0x4E00, 0x41], 400)
            _write_test_font(lat, [0x41, 0x30], 400)
            weights_cjk = {w: cjk for w in font_ops.TARGET_WEIGHTS}
            weights_lat = {w: lat for w in font_ops.TARGET_WEIGHTS}
            font_ops.build_weight_fonts(
                d / "built",
                d / "work",
                cjk_weights=weights_cjk,
                latin_weights=weights_lat,
                digits_weights=weights_lat,
                max_workers=1,
                latin_scale=0.9,
                digits_scale=0.9,
            )
            with TTFont(str(d / "built" / "400.ttf")) as merged:
                self.assertEqual(merged["head"].unitsPerEm, 1000)
                g_lat = merged["glyf"][merged.getBestCmap()[0x41]]
                self.assertEqual(g_lat.yMax, 450)
                g_cjk = merged["glyf"][merged.getBestCmap()[0x4E00]]
                self.assertEqual(g_cjk.yMax, 500)

        wf_text = (REPO_ROOT / ".github" / "workflows" / "build-mfga.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("align_metrics:", wf_text)
        self.assertIn("metrics_adjust:", wf_text)
        self.assertIn("--no-align-metrics", wf_text)
        self.assertIn("--metrics-adjust", wf_text)
        desc = build_cli.build_module_description(
            build_mode="variable-font",
            cjk_label="MiSans",
            cjk_fallback_label=None,
            latin_label="Google Sans Flex",
            digits_label="Google Sans Flex",
            mfga_version="1717180006",
            metrics_summary="latin=0.95",
        )
        self.assertIn("Scale: latin=0.95", desc)


class TestMonoAndItalic(unittest.TestCase):
    def _make_base_mfga_with_mono(self, zip_path: Path, work_root: Path) -> Path:
        src = work_root / "mfga_src"
        (src / "system" / "fonts").mkdir(parents=True)
        for w in (200, 400, 700):
            (src / "system" / "fonts" / f"{w}.ttf").write_bytes(b"static")
        (src / "module.prop").write_text(
            "id=MFGA\nname=Old\ndescription=Old\nversion=17.1\n",
            encoding="utf-8",
        )
        (src / "fonts.xml").write_text(
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<familyset version="23">\n'
            "    <family>\n"
            + "".join(f'        <font weight="{w}" style="normal">{w}.ttf</font>\n' for w in font_ops.TARGET_WEIGHTS)
            + "    </family>\n"
            '    <family name="monospace">\n'
            '        <font weight="400" style="normal">DroidSansMono.ttf</font>\n'
            "    </family>\n"
            '    <alias name="monaco" to="monospace" />\n'
            '    <family name="serif-monospace">\n'
            '        <font weight="400" style="normal">CutiveMono.ttf</font>\n'
            "    </family>\n"
            "</familyset>\n",
            encoding="utf-8",
        )
        with zipfile.ZipFile(zip_path, "w") as zf:
            for fp in src.rglob("*"):
                if fp.is_file():
                    zf.write(fp, fp.relative_to(src).as_posix())
        return zip_path

    def test_mono_vf_and_italic_replaces_monospace_family_in_fonts_xml(self) -> None:
        from PIL import Image

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            mono_dir = d / "mono"
            mono_dir.mkdir()
            _write_test_vf(mono_dir / "MapleMono[wght].ttf", [0x41, 0x30, 0x20, 0x3D])
            _write_test_vf(mono_dir / "MapleMono-Italic[wght].ttf", [0x41, 0x30, 0x20, 0x3D])

            lat_vf = d / "Lat-VF.ttf"
            _write_test_vf(lat_vf, [0x41, 0x30])

            mono_spec, mono_meta = font_ops.resolve_role_layer(
                "mono", mono_dir, d / "work", include_italic=True
            )
            self.assertIn("italic", mono_spec)
            self.assertEqual(mono_meta["italic"]["source_file"], "MapleMono-Italic[wght].ttf")

            mono_layer, _ = font_ops.build_mono_layer(d / "built", mono_spec)
            lat_spec, _ = font_ops.resolve_role_layer("latin", lat_vf, d / "work")
            layers, _ = font_ops.build_layered_fonts(
                d / "built", cjk_layer=None, latin_layer=lat_spec, digits_layer=lat_spec
            )

            mfga_zip = self._make_base_mfga_with_mono(d / "mfga.zip", d)
            out_zip = d / "out.zip"
            pack = mfga_pack.inject_layered_fonts_and_pack(
                mfga_zip=mfga_zip,
                layers=layers,
                output_zip=out_zip,
                work_dir=d / "pack_work",
                module_name="MFGA Mono Test",
                replace_cjk=False,
                mono_layer=mono_layer,
            )
            self.assertEqual(pack["monospace"]["action"], "replaced")
            with zipfile.ZipFile(out_zip) as zf:
                names = set(zf.namelist())
                self.assertIn("system/fonts/CustomMono-VF.ttf", names)
                self.assertIn("system/fonts/CustomMono-Italic-VF.ttf", names)
                xml_text = zf.read("fonts.xml").decode("utf-8")

            root = ET.fromstring(xml_text)
            mono_fam = [f for f in root.findall("family") if f.get("name") == "monospace"][0]
            normal_fonts = mono_fam.findall("font[@style='normal']")
            italic_fonts = mono_fam.findall("font[@style='italic']")
            self.assertEqual(len(normal_fonts), 9)
            self.assertEqual(len(italic_fonts), 9)
            self.assertEqual(normal_fonts[0].text.strip().splitlines()[0].strip(), "CustomMono-VF.ttf")
            self.assertEqual(italic_fonts[0].text.strip().splitlines()[0].strip(), "CustomMono-Italic-VF.ttf")
            serif_mono = [f for f in root.findall("family") if f.get("name") == "serif-monospace"][0]
            self.assertEqual(serif_mono.find("font").text.strip(), "CutiveMono.ttf")

            preview_png = d / "preview_mono.png"
            prev = font_preview.generate_preview_image(
                preview_png,
                mode="variable-font",
                module_name="MFGA Mono Test",
                inputs_summary={"cjk": "keep", "latin": "lat", "digits": "follow-latin", "mono": "Maple Mono"},
                vf_layers=layers,
                mono_layer=mono_layer,
            )
            self.assertTrue(prev["generated"])
            with Image.open(preview_png) as im:
                self.assertEqual(im.width, 1440)
                self.assertGreater(im.height, 1400)

    def test_mono_static_works_in_legacy_static_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            built = d / "built"
            built.mkdir()
            for w in font_ops.TARGET_WEIGHTS:
                _write_test_font(built / f"{w}.ttf", [0x4E00, 0x41], w)

            mono_dir = d / "mono_static"
            mono_dir.mkdir()
            _write_test_font(mono_dir / "JBMono-Regular.ttf", [0x41, 0x30], 400)
            _write_test_font(mono_dir / "JBMono-Bold.ttf", [0x41, 0x30], 700)
            _write_test_font(mono_dir / "JBMono-Italic.ttf", [0x41, 0x30], 400)

            mono_spec, _ = font_ops.resolve_role_layer(
                "mono", mono_dir, d / "work", include_italic=True
            )
            mono_layer, _ = font_ops.build_mono_layer(built, mono_spec)
            mfga_zip = self._make_base_mfga_with_mono(d / "mfga.zip", d)
            out_zip = d / "out_static.zip"
            pack = mfga_pack.inject_fonts_and_pack(
                mfga_zip=mfga_zip,
                built_fonts_dir=built,
                output_zip=out_zip,
                work_dir=d / "pack_work",
                module_name="MFGA Legacy Mono",
                mono_layer=mono_layer,
            )
            self.assertEqual(pack["monospace"]["action"], "replaced")
            with zipfile.ZipFile(out_zip) as zf:
                names = set(zf.namelist())
                self.assertIn("system/fonts/CustomMono-400.ttf", names)
                self.assertIn("system/fonts/CustomMono-700.ttf", names)
                self.assertIn("system/fonts/CustomMono-Italic-400.ttf", names)
                xml_text = zf.read("fonts.xml").decode("utf-8")
            root = ET.fromstring(xml_text)
            mono_fam = [f for f in root.findall("family") if f.get("name") == "monospace"][0]
            self.assertEqual(len(mono_fam.findall("font[@style='italic']")), 9)

    def test_italic_derived_from_slnt_and_ital_vf_axis_when_no_separate_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            lat_vf = d / "FlexSlnt-VF.ttf"
            _write_test_vf(
                lat_vf,
                [0x41, 0x30],
                extra_axes=[("slnt", -10.0, 0.0, 0.0)],
                extra_axis_deltas={"slnt": (45, 0)},
            )
            cjk_vf = d / "CJKSlnt-VF.ttf"
            _write_test_vf(
                cjk_vf,
                [0x4E00, 0x41],
                extra_axes=[("slnt", -10.0, 0.0, 0.0)],
                extra_axis_deltas={"slnt": (45, 0)},
            )

            lat_spec_on, _ = font_ops.resolve_role_layer("latin", lat_vf, d / "w1", include_italic=True)
            lat_spec_off, _ = font_ops.resolve_role_layer("latin", lat_vf, d / "w2", include_italic=False)
            cjk_spec, _ = font_ops.resolve_role_layer("cjk", cjk_vf, d / "w3", include_italic=True)
            self.assertIn("italic", lat_spec_on)
            self.assertNotIn("italic", lat_spec_off)
            self.assertNotIn("italic", cjk_spec)

            layers, _ = font_ops.build_layered_fonts(
                d / "built", cjk_layer=cjk_spec, latin_layer=lat_spec_on, digits_layer=lat_spec_on
            )
            lat_layer = layers[0]
            self.assertIn("italic", lat_layer)
            self.assertEqual(lat_layer["italic"]["filename"], "CustomLatin-Italic-VF.ttf")
            with TTFont(str(lat_layer["path"])) as f_norm, TTFont(str(lat_layer["italic"]["path"])) as f_it:
                inorm = instantiateVariableFont(f_norm, {"wght": 400.0}, inplace=False)
                iit = instantiateVariableFont(f_it, {"wght": 400.0}, inplace=False)
                gn = inorm.getBestCmap()[0x41]
                x0 = [pt[0] for pt in inorm["glyf"][gn].getCoordinates(inorm["glyf"])[0]]
                x1 = [pt[0] for pt in iit["glyf"][gn].getCoordinates(iit["glyf"])[0]]
                self.assertEqual(max(abs(b - a) for a, b in zip(x0, x1)), 45)

    def test_separate_italic_file_preferred_over_axis_derivation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            font_dir = d / "fam"
            font_dir.mkdir()
            _write_test_vf(
                font_dir / "Inter[slnt,wght].ttf",
                [0x41, 0x30],
                extra_axes=[("slnt", -10.0, 0.0, 0.0)],
            )
            _write_test_vf(font_dir / "Inter-Italic[wght].ttf", [0x41, 0x30])
            spec, meta = font_ops.resolve_role_layer("latin", font_dir, d / "work", include_italic=True)
            self.assertEqual(spec["italic"]["path"].name, "Inter-Italic[wght].ttf")
            self.assertEqual(meta["italic"]["mode"], "variable-font")

    def test_workflow_mono_and_italic_inputs_under_limit_and_description(self) -> None:
        wf_text = (REPO_ROOT / ".github" / "workflows" / "build-mfga.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("mono_source:", wf_text)
        self.assertIn("custom_mono_url:", wf_text)
        self.assertIn("include_italic:", wf_text)
        self.assertIn("--mono", wf_text)
        self.assertIn("--no-italic", wf_text)
        desc = build_cli.build_module_description(
            build_mode="variable-font",
            cjk_label="MiSans",
            cjk_fallback_label=None,
            latin_label="Google Sans Flex",
            digits_label="Google Sans Flex",
            mfga_version="1717180006",
            mono_label="Maple Mono",
        )
        self.assertIn("Mono: Maple Mono", desc)


class TestTrueVariableFontMode(unittest.TestCase):
    _MISANS_INSTANCES = [
        ("Thin", 150.0),
        ("ExtraLight", 200.0),
        ("Light", 250.0),
        ("Normal", 305.0),
        ("Regular", 330.0),
        ("Medium", 380.0),
        ("Demibold", 450.0),
        ("Semibold", 520.0),
        ("Bold", 630.0),
        ("Heavy", 700.0),
    ]

    def test_normalize_nonstandard_vf_wght_axis_via_avar(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "MiSansVF-test.ttf"
            dst = Path(td) / "MiSansVF-remapped.ttf"
            _write_test_vf(
                src,
                [0x4E2D],
                wght_range=(150.0, 330.0, 700.0),
                instances=self._MISANS_INSTANCES,
                with_stat=True,
            )
            with TTFont(str(src)) as f:
                meta = font_ops.normalize_vf_wght_axis(f)
                self.assertTrue(meta["remapped"])
                w_axis = [a for a in f["fvar"].axes if a.axisTag == "wght"][0]
                self.assertEqual((w_axis.minValue, w_axis.defaultValue, w_axis.maxValue), (100.0, 400.0, 900.0))
                seg = f["avar"].segments["wght"]
                self.assertEqual(seg[-1.0], -1.0)
                self.assertEqual(seg[0.0], 0.0)
                self.assertEqual(seg[1.0], 1.0)
                stat_vals = {
                    f["name"].getDebugName(av.ValueNameID): av.Value
                    for av in f["STAT"].table.AxisValueArray.AxisValue
                }
                self.assertEqual(stat_vals["Regular"], 400.0)
                self.assertEqual(stat_vals["Bold"], 700.0)
                self.assertEqual(stat_vals["Heavy"], 900.0)
                f.save(str(dst))

            with TTFont(str(src)) as f_orig, TTFont(str(dst)) as f_new:
                g_name = f_orig.getBestCmap()[0x4E2D]
                for css_w, orig_w in [(400.0, 330.0), (700.0, 630.0)]:
                    i_orig = instantiateVariableFont(f_orig, {"wght": orig_w}, inplace=False)
                    i_new = instantiateVariableFont(f_new, {"wght": css_w}, inplace=False)
                    c1 = list(i_orig["glyf"][g_name].getCoordinates(i_orig["glyf"])[0])
                    c2 = list(i_new["glyf"][g_name].getCoordinates(i_new["glyf"])[0])
                    max_diff = max(max(abs(a[0] - b[0]), abs(a[1] - b[1])) for a, b in zip(c1, c2))
                    self.assertEqual(max_diff, 0)

    def test_standard_vf_wght_axis_left_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "Std-VF.ttf"
            _write_test_vf(
                src,
                [0x41],
                wght_range=(100.0, 400.0, 900.0),
                instances=[("Thin", 100.0), ("Regular", 400.0), ("Bold", 700.0), ("Heavy", 900.0)],
            )
            with TTFont(str(src)) as f:
                meta = font_ops.normalize_vf_wght_axis(f)
                self.assertFalse(meta["remapped"])
                self.assertNotIn("avar", f)
                w_axis = [a for a in f["fvar"].axes if a.axisTag == "wght"][0]
                self.assertEqual((w_axis.minValue, w_axis.defaultValue, w_axis.maxValue), (100.0, 400.0, 900.0))

    def test_build_vf_fonts_separates_cjk_latin_and_strips_pua(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            lat_p = d / "LatinFlex-VF.ttf"
            cjk_p = d / "CJK-VF.ttf"
            _write_test_vf(
                lat_p,
                [0x41, 0x30, 0xE001],
                wght_range=(1.0, 400.0, 1000.0),
                extra_axes=[("opsz", 8.0, 18.0, 144.0)],
            )
            _write_test_vf(
                cjk_p,
                [0x4E00, 0x41, 0x30, 0xE002],
                wght_range=(150.0, 330.0, 700.0),
                instances=self._MISANS_INSTANCES,
            )
            layers, _rep = font_ops.build_vf_fonts(
                d / "out_vf",
                cjk_vf=cjk_p,
                latin_vf=lat_p,
                digits_vf=lat_p,
                strip_pua=True,
            )
            self.assertEqual([l["filename"] for l in layers], ["CustomLatin-VF.ttf", "CustomCJK-VF.ttf"])
            with TTFont(str(layers[0]["path"])) as lf:
                self.assertEqual([a.axisTag for a in lf["fvar"].axes], ["wght"])
                lcm = lf.getBestCmap()
                self.assertIn(0x41, lcm)
                self.assertIn(0x30, lcm)
                self.assertNotIn(0xE001, lcm)
            with TTFont(str(layers[1]["path"])) as cf:
                w_axis = [a for a in cf["fvar"].axes if a.axisTag == "wght"][0]
                self.assertEqual((w_axis.minValue, w_axis.defaultValue, w_axis.maxValue), (100.0, 400.0, 900.0))
                self.assertIn("avar", cf)
                ccm = cf.getBestCmap()
                self.assertIn(0x4E00, ccm)
                self.assertNotIn(0x41, ccm)
                self.assertNotIn(0x30, ccm)
                self.assertNotIn(0xE002, ccm)

    def test_inject_vf_fonts_rewrites_fonts_xml_and_removes_static_weights(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            lat_p = d / "Latin-VF.ttf"
            cjk_p = d / "CJK-VF.ttf"
            fb_src = d / "L3.ttf"
            _write_test_vf(lat_p, [0x41, 0x30], wght_range=(1.0, 400.0, 1000.0))
            _write_test_vf(
                cjk_p,
                [0x4E00, 0x41, 0x30],
                wght_range=(150.0, 330.0, 700.0),
                instances=self._MISANS_INSTANCES,
            )
            _write_test_font(fb_src, [0x4E00, 0x41, 0x20000], 400)

            out_vf = d / "out_vf"
            layers, _ = font_ops.build_vf_fonts(out_vf, cjk_vf=cjk_p, latin_vf=lat_p, digits_vf=lat_p)
            fb_out = out_vf / "CustomCJK-Fallback.ttf"
            fb_rep = font_ops.build_cjk_fallback_font(
                fb_src,
                main_weight_fonts={400: layers[1]["path"]},
                out_path=fb_out,
                extra_covered_fonts=[layers[0]["path"]],
            )
            self.assertTrue(fb_rep["generated"])
            self.assertEqual(fb_rep["missing_codepoints"], 1)
            with TTFont(str(fb_out)) as fbf:
                self.assertIn(0x20000, fbf.getBestCmap())
                self.assertNotIn(0x41, fbf.getBestCmap())
                self.assertNotIn(0x4E00, fbf.getBestCmap())

            src = d / "mfga_src"
            (src / "system" / "fonts").mkdir(parents=True)
            for w in (200, 400, 700):
                (src / "system" / "fonts" / f"{w}.ttf").write_bytes(b"static")
            (src / "module.prop").write_text(
                "id=MFGA\nname=Old Name\nversion=17.1\nupdateJson=https://example.com/u.json\n",
                encoding="utf-8",
            )
            (src / "fonts.xml").write_text(
                '<?xml version="1.0" encoding="utf-8"?>\n'
                '<familyset version="23">\n'
                "    <family>\n"
                + "".join(f'        <font weight="{w}" style="normal">{w}.ttf</font>\n' for w in font_ops.TARGET_WEIGHTS)
                + "    </family>\n"
                '    <family name="serif">\n'
                + "".join(f'        <font weight="{w}" style="normal">{w}.ttf</font>\n' for w in font_ops.TARGET_WEIGHTS)
                + "    </family>\n"
                '    <family lang="zh,zh-Hans,zh-Hant">\n'
                '        <font weight="100" style="normal">200.ttf</font>\n'
                '        <font weight="200" style="normal">200.ttf</font>\n'
                '        <font weight="300" style="normal">300.ttf</font>\n'
                '        <font weight="400" style="normal">400.ttf</font>\n'
                '        <font weight="700" style="normal">700.ttf</font>\n'
                "    </family>\n"
                '    <family lang="zh-Hans">\n'
                + "".join(f'        <font weight="{w}" style="normal">{w}.ttf</font>\n' for w in font_ops.TARGET_WEIGHTS)
                + "    </family>\n"
                "</familyset>\n",
                encoding="utf-8",
            )
            mfga_zip = d / "mfga.zip"
            with zipfile.ZipFile(mfga_zip, "w") as zf:
                for fp in src.rglob("*"):
                    if fp.is_file():
                        zf.write(fp, fp.relative_to(src).as_posix())

            out_zip = d / "out.zip"
            pack = mfga_pack.inject_vf_fonts_and_pack(
                mfga_zip=mfga_zip,
                vf_layers=layers,
                output_zip=out_zip,
                work_dir=d / "work",
                module_name="MFGA VF Test",
                fallback_font=fb_out,
                replace_cjk=True,
            )
            self.assertTrue(pack["fallback"]["inserted"])
            with zipfile.ZipFile(out_zip) as zf:
                names = set(zf.namelist())
                self.assertIn("system/fonts/CustomLatin-VF.ttf", names)
                self.assertIn("system/fonts/CustomCJK-VF.ttf", names)
                self.assertIn("system/fonts/CustomCJK-Fallback.ttf", names)
                self.assertNotIn("system/fonts/200.ttf", names)
                self.assertNotIn("system/fonts/400.ttf", names)
                self.assertNotIn("system/fonts/700.ttf", names)
                xml_text = zf.read("fonts.xml").decode("utf-8")

            self.assertNotRegex(xml_text, r"\b[1-9]00\.ttf\b")
            root = ET.fromstring(xml_text)
            fams = root.findall("family")
            # Untitled Latin then untitled CJK, then serif, zh-multi, zh-Hans, fallback
            self.assertEqual(fams[0].find("font").text.strip().splitlines()[0].strip(), "CustomLatin-VF.ttf")
            self.assertEqual(fams[1].find("font").text.strip().splitlines()[0].strip(), "CustomCJK-VF.ttf")
            axis_vals = [el.get("stylevalue") for el in fams[0].findall("font/axis[@tag='wght']")]
            self.assertEqual(axis_vals, [str(w) for w in font_ops.TARGET_WEIGHTS])
            serif_fam = [f for f in fams if f.get("name") == "serif"][0]
            self.assertEqual(serif_fam.find("font").text.strip().splitlines()[0].strip(), "CustomCJK-VF.ttf")
            zh_multi = [f for f in fams if f.get("lang") == "zh,zh-Hans,zh-Hant"][0]
            self.assertEqual(zh_multi.find("font").text.strip().splitlines()[0].strip(), "CustomCJK-VF.ttf")
            zh_hans = [f for f in fams if f.get("lang") == "zh-Hans"][0]
            self.assertEqual(zh_hans.find("font").text.strip().splitlines()[0].strip(), "CustomCJK-VF.ttf")
            self.assertEqual(fams[-1].find("font").text.strip(), "CustomCJK-Fallback.ttf")


class TestCjkFallback(unittest.TestCase):
    def test_cjk_fallback_only_fills_missing_codepoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            built_dir = d / "built"
            built_dir.mkdir()
            main_fonts = {}
            for w in font_ops.TARGET_WEIGHTS:
                p = built_dir / f"{w}.ttf"
                _write_test_font(p, [0x4E00], w)
                main_fonts[w] = p
            before = {w: p.read_bytes() for w, p in main_fonts.items()}

            fallback_src = d / "MiSansL3.otf"
            _write_test_font(fallback_src, [0x4E00, 0x20000], 400)
            fallback_out = built_dir / "CustomCJK-Fallback.ttf"

            report = font_ops.build_cjk_fallback_font(fallback_src, main_fonts, fallback_out)
            self.assertTrue(report["generated"])
            self.assertEqual(report["missing_codepoints"], 1)

            with TTFont(str(fallback_out)) as fb:
                self.assertIn(0x20000, fb.getBestCmap())
                self.assertNotIn(0x4E00, fb.getBestCmap())
                self.assertEqual(fb["OS/2"].usWeightClass, 400)
            for w, p in main_fonts.items():
                self.assertEqual(p.read_bytes(), before[w])
                with TTFont(str(p)) as mf:
                    self.assertIn(0x4E00, mf.getBestCmap())
                    self.assertEqual(mf["OS/2"].usWeightClass, w)

            # Minimal MFGA module: fonts.xml + module.prop, then pack with the fallback font.
            src = d / "mfga_src"
            (src / "system" / "fonts").mkdir(parents=True)
            for w in font_ops.TARGET_WEIGHTS:
                (src / "system" / "fonts" / f"{w}.ttf").write_bytes(b"placeholder")
            (src / "module.prop").write_text(
                "id=MFGA\nname=Old Name\nversion=1.0\nupdateJson=https://example.com/u.json\n",
                encoding="utf-8",
            )
            (src / "fonts.xml").write_text(
                '<?xml version="1.0" encoding="utf-8"?>\n'
                '<familyset version="23">\n'
                '    <family lang="zh">\n'
                '        <font weight="400" style="normal">400.ttf</font>\n'
                "    </family>\n"
                "</familyset>\n",
                encoding="utf-8",
            )
            mfga_zip = d / "mfga.zip"
            with zipfile.ZipFile(mfga_zip, "w") as zf:
                for f in src.rglob("*"):
                    if f.is_file():
                        zf.write(f, f.relative_to(src).as_posix())

            out_zip = d / "out.zip"
            pack = mfga_pack.inject_fonts_and_pack(
                mfga_zip=mfga_zip,
                built_fonts_dir=built_dir,
                output_zip=out_zip,
                work_dir=d / "work",
                module_name="MFGA Test",
                fallback_font=fallback_out,
            )
            self.assertTrue(pack["fallback"]["inserted"])
            self.assertIn("system/fonts/CustomCJK-Fallback.ttf", zipfile.ZipFile(out_zip).namelist())

            with zipfile.ZipFile(out_zip) as zf:
                xml_bytes = zf.read("fonts.xml")
            root = ET.fromstring(xml_bytes)
            last_family = root.findall("family")[-1]
            self.assertEqual(last_family.get("lang"), "zh")
            self.assertEqual(last_family.find("font").text, "CustomCJK-Fallback.ttf")

    def test_resolve_single_weight_instantiates_only_target_weight_for_vf(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            vf_path = d / "MiSansVF-test.ttf"
            _write_test_vf(
                vf_path,
                [0x4E2D],
                wght_range=(150.0, 330.0, 700.0),
                instances=TestTrueVariableFontMode._MISANS_INSTANCES,
            )
            work_dir = d / "work"
            out_path, meta = font_ops.resolve_single_weight(
                "cjk-fallback",
                vf_path,
                work_dir,
                target_weight=400,
                prefer_vf=True,
            )
            self.assertEqual(meta["mode"], "variable-instantiated-single")
            self.assertEqual(out_path.name, "400.ttf")
            written = sorted(p.name for p in (work_dir / "vf_cjk-fallback").iterdir())
            self.assertEqual(written, ["400.ttf"])
            with TTFont(str(out_path)) as inst:
                self.assertNotIn("fvar", inst)
                self.assertEqual(inst["OS/2"].usWeightClass, 400)

    def test_misans_l3_preset_is_fallback_only(self) -> None:
        presets = json.loads((REPO_ROOT / "presets" / "fonts.json").read_text(encoding="utf-8"))
        l3 = presets["misans-l3"]
        self.assertEqual(l3["roles"], ["cjk-fallback"])
        self.assertIn("Regular", l3["description"])
        self.assertIn("不可单独作主字体", l3["description"])


class TestVariableFontInstantiation(unittest.TestCase):
    def test_narrow_wght_axis_reuses_clamped_instances(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vf_path = Path(td) / "NarrowAxis-VF.ttf"
            fb = FontBuilder(1000, isTTF=True)
            glyph_order = [".notdef", "uni0041"]
            fb.setupGlyphOrder(glyph_order)
            fb.setupCharacterMap({0x41: "uni0041"})

            pen = TTGlyphPen(None)
            fb.setupGlyf({".notdef": pen.glyph(), "uni0041": pen.glyph()})
            fb.setupHorizontalMetrics({".notdef": (500, 0), "uni0041": (500, 0)})
            fb.setupHorizontalHeader(ascent=800, descent=-200)
            fb.setupNameTable({"familyName": "NarrowAxis", "styleName": "Regular"})
            fb.setupOS2(
                sTypoAscender=800,
                sTypoDescender=-200,
                usWinAscent=800,
                usWinDescent=200,
                usWeightClass=400,
            )
            fb.setupPost()
            font = fb.font
            from fontTools.ttLib import newTable

            fvar = newTable("fvar")
            from fontTools.ttLib.tables._f_v_a_r import Axis

            axis = Axis()
            axis.axisTag = "wght"
            axis.minValue = 400.0
            axis.defaultValue = 400.0
            axis.maxValue = 700.0
            axis.flags = 0
            axis.axisNameID = 256
            opsz = Axis()
            opsz.axisTag = "opsz"
            opsz.minValue = 10.0
            opsz.defaultValue = 14.0
            opsz.maxValue = 40.0
            opsz.flags = 0
            opsz.axisNameID = 257
            fvar.axes = [axis, opsz]
            fvar.instances = []
            font["fvar"] = fvar
            font.save(str(vf_path))

            mapping = font_ops.instantiate_vf_weights(vf_path, Path(td) / "out")
            self.assertEqual(mapping[100], mapping[400])
            self.assertEqual(mapping[200], mapping[400])
            self.assertEqual(mapping[300], mapping[400])
            self.assertEqual(mapping[800], mapping[700])
            self.assertEqual(mapping[900], mapping[700])
            self.assertEqual(len({p.resolve() for p in mapping.values()}), 4)
            with TTFont(str(mapping[400])) as inst:
                self.assertNotIn("fvar", inst)


class TestParallelWeightBuild(unittest.TestCase):
    def test_parallel_matches_serial_results(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            cjk_w = {}
            lat_w = {}
            for w in font_ops.TARGET_WEIGHTS:
                cp = d / f"cjk{w}.ttf"
                lp = d / f"lat{w}.ttf"
                _write_test_font(cp, [0x4E00, 0x41], w)
                _write_test_font(lp, [0x41, 0x42], w)
                cjk_w[w] = cp
                lat_w[w] = lp

            r_ser = font_ops.build_weight_fonts(d / "ser", d / "wser", cjk_w, lat_w, None, max_workers=1)
            r_par = font_ops.build_weight_fonts(d / "par", d / "wpar", cjk_w, lat_w, None, max_workers=4)
            self.assertEqual(set(r_ser["weights"].keys()), set(r_par["weights"].keys()))
            for w in font_ops.TARGET_WEIGHTS:
                with TTFont(str(d / "ser" / f"{w}.ttf")) as a, TTFont(str(d / "par" / f"{w}.ttf")) as b:
                    self.assertEqual(a["OS/2"].usWeightClass, b["OS/2"].usWeightClass)
                    self.assertEqual(a.getBestCmap(), b.getBestCmap())


if __name__ == "__main__":
    unittest.main()
