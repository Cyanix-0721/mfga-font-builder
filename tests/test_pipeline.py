#!/usr/bin/env python3
"""Offline unit and end-to-end verification tests for mfga-font-builder."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import font_ops
import mfga_pack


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


if __name__ == "__main__":
    unittest.main()
