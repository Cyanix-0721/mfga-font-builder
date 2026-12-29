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
from fontTools.ttLib import TTFont

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import build as build_cli
import font_ops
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
            fallback_out = built_dir / "MiSansL3-Fallback.ttf"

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
            self.assertIn("system/fonts/MiSansL3-Fallback.ttf", zipfile.ZipFile(out_zip).namelist())

            with zipfile.ZipFile(out_zip) as zf:
                xml_bytes = zf.read("fonts.xml")
            root = ET.fromstring(xml_bytes)
            last_family = root.findall("family")[-1]
            self.assertEqual(last_family.get("lang"), "zh")
            self.assertEqual(last_family.find("font").text, "MiSansL3-Fallback.ttf")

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
