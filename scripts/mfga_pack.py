#!/usr/bin/env python3
"""MFGA base module fetcher, font injector, XML/prop patcher, and zip packager."""

from __future__ import annotations

import logging
import os
import re
import shutil
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests
from fontTools.ttLib import TTFont

from font_ops import TARGET_WEIGHTS

logger = logging.getLogger("mfga.pack")

UPSTREAM_RELEASES_API = (
    "https://api.github.com/repos/Numbersf/MakeFontsGreatAgain/releases"
)
UPSTREAM_UPDATE2_JSON = (
    "https://raw.githubusercontent.com/Numbersf/MakeFontsGreatAgain/main/update2.json"
)
UPSTREAM_UPDATE_JSON = (
    "https://raw.githubusercontent.com/Numbersf/MakeFontsGreatAgain/main/update.json"
)


def download_file(url: str, dest: Path, timeout: int = 120) -> Path:
    """Download a file via HTTP/HTTPS with streaming and GitHub token support if present."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    headers = {"User-Agent": "mfga-font-builder/1.0"}
    gh_token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if gh_token and "github.com" in url:
        headers["Authorization"] = f"Bearer {gh_token}"

    logger.info("Downloading %s -> %s", url, dest)
    with requests.get(url, headers=headers, stream=True, timeout=timeout) as resp:
        resp.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in resp.iter_content(chunk_size=1024 * 256):
                if chunk:
                    f.write(chunk)
    return dest


def resolve_mfga_download_url(mode: str) -> Tuple[str, str]:
    """Resolve latest-selfuse or latest MFGA release download URL and version string."""
    headers = {
        "User-Agent": "mfga-font-builder/1.0",
        "Accept": "application/vnd.github+json",
    }
    gh_token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"

    want_selfuse = mode == "latest-selfuse"

    # 1. Try GitHub Releases API first (most up-to-date)
    try:
        resp = requests.get(UPSTREAM_RELEASES_API, headers=headers, timeout=30)
        resp.raise_for_status()
        releases = resp.json()
        for rel in releases:
            tag = rel.get("tag_name", "unknown")
            for asset in rel.get("assets", []):
                name = asset.get("name", "")
                dl = asset.get("browser_download_url", "")
                if not name.lower().endswith(".zip") or not dl:
                    continue
                is_selfuse = "selfuse" in name.lower()
                if want_selfuse and is_selfuse:
                    return dl, tag
                if not want_selfuse and not is_selfuse and name.lower().startswith("mfga"):
                    return dl, tag
    except Exception as exc:
        logger.warning("GitHub Releases API lookup failed (%s); trying update JSON fallback.", exc)

    # 2. Fallback to update2.json (SELFUSE) or update.json (standard)
    fallback_url = UPSTREAM_UPDATE2_JSON if want_selfuse else UPSTREAM_UPDATE_JSON
    resp = requests.get(fallback_url, headers={"User-Agent": "mfga-font-builder/1.0"}, timeout=30)
    resp.raise_for_status()
    data = resp.json()
    return data["zipUrl"], str(data.get("version", "unknown"))


def fetch_or_locate_mfga_zip(source: str, work_dir: Path) -> Tuple[Path, str]:
    """Obtain the base MFGA .zip from local path, direct URL, or GitHub release mode."""
    if source in {"latest-selfuse", "latest"}:
        url, ver = resolve_mfga_download_url(source)
        filename = url.rsplit("/", 1)[-1] or f"MFGA-{ver}.zip"
        return download_file(url, work_dir / filename), ver

    if source.startswith(("http://", "https://")):
        filename = source.rsplit("/", 1)[-1].split("?")[0] or "MFGA-base.zip"
        return download_file(source, work_dir / filename), "custom-url"

    local_path = Path(source).expanduser().resolve()
    if not local_path.is_file():
        raise FileNotFoundError(f"MFGA base zip not found: {local_path}")
    return local_path, local_path.stem


def find_primary_font_dir(module_root: Path) -> Path:
    """Locate the directory inside MFGA holding 100.ttf..900.ttf (or fallback system/fonts)."""
    for candidate in module_root.rglob("400.ttf"):
        if candidate.is_file():
            return candidate.parent

    # Fallback: common MFGA paths
    for rel in ("system/fonts", "fonts"):
        p = module_root / rel
        if p.is_dir():
            return p

    target = module_root / "system" / "fonts"
    target.mkdir(parents=True, exist_ok=True)
    return target


def patch_module_prop(
    module_root: Path,
    module_name: Optional[str],
    keep_update_json: bool = False,
) -> Dict[str, str]:
    """Update module.prop name and optionally strip updateJson to prevent overwrite."""
    prop_path = module_root / "module.prop"
    if not prop_path.is_file():
        logger.warning("module.prop not found in %s", module_root)
        return {}

    lines = prop_path.read_text(encoding="utf-8", errors="replace").splitlines()
    new_lines: List[str] = []
    parsed: Dict[str, str] = {}

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            new_lines.append(line)
            continue
        key, val = line.split("=", 1)
        key_clean = key.strip()
        if key_clean == "updateJson" and not keep_update_json:
            continue
        if key_clean == "name" and module_name:
            val = module_name
        parsed[key_clean] = val.strip()
        new_lines.append(f"{key_clean}={val.strip()}")

    prop_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    return parsed


def validate_fonts_xml(module_root: Path) -> List[str]:
    """Validate XML syntax of all *font*.xml files in the module root and subfolders."""
    checked: List[str] = []
    for xml_path in sorted(module_root.rglob("*.xml")):
        if "font" not in xml_path.name.lower():
            continue
        ET.parse(str(xml_path))
        checked.append(str(xml_path.relative_to(module_root)))
    return checked


def inject_fonts_and_pack(
    mfga_zip: Path,
    built_fonts_dir: Path,
    output_zip: Path,
    work_dir: Path,
    module_name: Optional[str] = None,
    keep_update_json: bool = False,
) -> Dict[str, object]:
    """Extract MFGA base zip, replace 100..900.ttf, validate, and repackage flashable zip."""
    extract_dir = work_dir / "mfga_unpacked"
    if extract_dir.exists():
        shutil.rmtree(extract_dir)
    extract_dir.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(mfga_zip, "r") as zf:
        zf.extractall(extract_dir)

    # Handle case where zip has a single top-level directory wrapping module.prop
    module_root = extract_dir
    if not (module_root / "module.prop").is_file():
        subdirs = [p for p in extract_dir.iterdir() if p.is_dir()]
        if len(subdirs) == 1 and (subdirs[0] / "module.prop").is_file():
            module_root = subdirs[0]

    target_font_dir = find_primary_font_dir(module_root)
    replaced: List[str] = []
    for w in TARGET_WEIGHTS:
        src = built_fonts_dir / f"{w}.ttf"
        if not src.is_file():
            raise FileNotFoundError(f"Missing generated weight font: {src}")
        # Verify font parses cleanly before injection
        with TTFont(str(src), lazy=True) as f:
            if "cmap" not in f or "head" not in f:
                raise ValueError(f"Invalid font tables in {src}")
        dst = target_font_dir / f"{w}.ttf"
        shutil.copy2(src, dst)
        replaced.append(str(dst.relative_to(module_root)))

    prop_meta = patch_module_prop(
        module_root,
        module_name=module_name,
        keep_update_json=keep_update_json,
    )
    xml_checked = validate_fonts_xml(module_root)

    output_zip.parent.mkdir(parents=True, exist_ok=True)
    if output_zip.exists():
        output_zip.unlink()

    with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zout:
        for file_path in sorted(module_root.rglob("*")):
            if file_path.is_dir():
                continue
            rel = file_path.relative_to(module_root)
            if "__MACOSX" in rel.parts or file_path.name == ".DS_Store":
                continue
            zout.write(file_path, arcname=rel.as_posix())

    # Post-pack integrity check
    with zipfile.ZipFile(output_zip, "r") as zcheck:
        names = set(zcheck.namelist())
        if "module.prop" not in names:
            raise RuntimeError("Packaged zip is missing top-level module.prop!")

    return {
        "output_zip": str(output_zip),
        "target_font_dir": str(target_font_dir.relative_to(module_root)),
        "replaced_files": replaced,
        "xml_validated": xml_checked,
        "module_prop": prop_meta,
    }


def slugify_name(name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-")
    return slug or "MFGA-Custom"
