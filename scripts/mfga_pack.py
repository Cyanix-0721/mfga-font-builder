#!/usr/bin/env python3
"""MFGA base module fetcher, font injector, XML/prop patcher, and zip packager."""

from __future__ import annotations

import logging
import os
import re
import shutil
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse
from xml.sax.saxutils import escape as xml_escape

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


RETRYABLE_HTTP_STATUSES = frozenset({408, 429, 500, 502, 503, 504})


def download_file(
    url: str,
    dest: Path,
    timeout: int = 120,
    max_retries: int = 3,
    backoff_seconds: float = 2.0,
) -> Path:
    """Download a file via HTTP/HTTPS with streaming, transient-error retries, and atomic write."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    headers = {"User-Agent": "mfga-font-builder/1.0"}
    gh_token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    host = (urlparse(url).hostname or "").lower()
    if gh_token and host == "api.github.com":
        headers["Authorization"] = f"Bearer {gh_token}"

    tmp_dest = dest.with_name(f"{dest.name}.part")
    total_attempts = max(1, max_retries + 1)

    for attempt in range(1, total_attempts + 1):
        try:
            if attempt == 1:
                logger.info("Downloading %s -> %s", url, dest)
            else:
                logger.warning(
                    "Retrying download (%d/%d) %s -> %s",
                    attempt,
                    total_attempts,
                    url,
                    dest,
                )
            bytes_written = 0
            with requests.get(url, headers=headers, stream=True, timeout=timeout) as resp:
                resp.raise_for_status()
                with open(tmp_dest, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=1024 * 256):
                        if chunk:
                            f.write(chunk)
                            bytes_written += len(chunk)
                resp_headers = getattr(resp, "headers", None)
                raw_len = resp_headers.get("Content-Length") if hasattr(resp_headers, "get") else None
                content_encoding = resp_headers.get("Content-Encoding") if hasattr(resp_headers, "get") else None
                expected_len = (
                    int(raw_len)
                    if isinstance(raw_len, (str, int)) and str(raw_len).isdigit()
                    else None
                )
                has_encoding = isinstance(content_encoding, str) and bool(content_encoding.strip())
                if expected_len is not None and not has_encoding and bytes_written < expected_len:
                    raise requests.exceptions.ChunkedEncodingError(
                        f"Incomplete download for {url}: got {bytes_written} of {expected_len} bytes"
                    )
            tmp_dest.replace(dest)
            return dest
        except (
            requests.exceptions.ChunkedEncodingError,
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
            requests.exceptions.HTTPError,
        ) as exc:
            if tmp_dest.exists():
                tmp_dest.unlink()
            retryable = True
            if isinstance(exc, requests.exceptions.HTTPError):
                status = exc.response.status_code if exc.response is not None else None
                retryable = status in RETRYABLE_HTTP_STATUSES
            if not retryable or attempt >= total_attempts:
                raise
            delay = backoff_seconds * (2 ** (attempt - 1))
            logger.warning(
                "Download failed (%s); retrying in %.1fs...",
                exc,
                delay,
            )
            if delay > 0:
                time.sleep(delay)

    raise RuntimeError(f"Download failed unexpectedly for {url}")


def _github_api_headers() -> Dict[str, str]:
    headers = {
        "User-Agent": "mfga-font-builder/1.0",
        "Accept": "application/vnd.github+json",
    }
    gh_token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"
    return headers


def resolve_github_release_asset(
    repo: str,
    asset_regex: str,
    timeout: int = 30,
    cache: Optional[Dict[str, dict]] = None,
) -> Tuple[str, str, str]:
    """Resolve the unique matching asset from a GitHub repo's latest stable release."""
    api_url = f"https://api.github.com/repos/{repo}/releases/latest"
    if cache is not None and repo in cache:
        release = cache[repo]
    else:
        resp = requests.get(api_url, headers=_github_api_headers(), timeout=timeout)
        resp.raise_for_status()
        release = resp.json()
        if cache is not None:
            cache[repo] = release

    tag = str(release.get("tag_name") or "unknown")
    pattern = re.compile(asset_regex)
    matches: List[Tuple[str, str]] = []
    for asset in release.get("assets", []):
        name = str(asset.get("name") or "")
        dl = str(asset.get("browser_download_url") or "")
        if dl and pattern.search(name):
            matches.append((dl, name))

    if not matches:
        raise ValueError(
            f"No release asset matched {asset_regex!r} in {repo}@{tag}"
        )
    if len(matches) > 1:
        names = ", ".join(name for _, name in matches)
        raise ValueError(
            f"Multiple release assets matched {asset_regex!r} in {repo}@{tag}: {names}"
        )

    dl_url, asset_name = matches[0]
    return dl_url, tag, asset_name


def resolve_preset_download_url(
    preset_name: str,
    preset: dict,
    timeout: int = 30,
    cache: Optional[Dict[str, dict]] = None,
) -> Tuple[str, Dict[str, object]]:
    """Resolve a preset URL via GitHub Releases latest API with pinned URL fallback."""
    fallback_url = str(preset["url"])
    repo = preset.get("github_repo")
    asset_regex = preset.get("asset_regex")
    if repo and asset_regex:
        try:
            dl_url, tag, asset_name = resolve_github_release_asset(
                str(repo),
                str(asset_regex),
                timeout=timeout,
                cache=cache,
            )
            logger.info(
                "Resolved preset '%s' to latest release %s@%s (%s)",
                preset_name,
                repo,
                tag,
                asset_name,
            )
            return dl_url, {
                "strategy": "github-latest",
                "repo": str(repo),
                "tag": tag,
                "asset": asset_name,
                "url": dl_url,
                "fallback_url": fallback_url,
            }
        except Exception as exc:
            logger.warning(
                "Failed to resolve latest release for preset '%s' (%s); falling back to pinned URL %s",
                preset_name,
                exc,
                fallback_url,
            )
            return fallback_url, {
                "strategy": "pinned-fallback",
                "repo": str(repo),
                "url": fallback_url,
                "error": str(exc),
            }

    return fallback_url, {
        "strategy": "direct",
        "url": fallback_url,
    }


def resolve_mfga_download_url(mode: str) -> Tuple[str, str]:
    """Resolve latest-selfuse or latest MFGA release download URL and version string."""
    headers = _github_api_headers()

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
    module_description: Optional[str] = None,
) -> Dict[str, str]:
    """Update module.prop name/description and optionally strip updateJson to prevent overwrite."""
    prop_path = module_root / "module.prop"
    if not prop_path.is_file():
        logger.warning("module.prop not found in %s", module_root)
        return {}

    desc_clean: Optional[str] = None
    if module_description is not None:
        desc_clean = " ".join(module_description.splitlines()).strip() or None

    lines = prop_path.read_text(encoding="utf-8", errors="replace").splitlines()
    new_lines: List[str] = []
    parsed: Dict[str, str] = {}
    saw_name = False
    saw_description = False

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            new_lines.append(line)
            continue
        key, val = line.split("=", 1)
        key_clean = key.strip()
        if key_clean == "updateJson" and not keep_update_json:
            continue
        if key_clean == "name":
            saw_name = True
            if module_name:
                val = module_name
        elif key_clean == "description":
            saw_description = True
            if desc_clean is not None:
                val = desc_clean
        parsed[key_clean] = val.strip()
        new_lines.append(f"{key_clean}={val.strip()}")

    if module_name and not saw_name:
        parsed["name"] = module_name.strip()
        new_lines.append(f"name={parsed['name']}")
    if desc_clean is not None and not saw_description:
        parsed["description"] = desc_clean
        new_lines.append(f"description={desc_clean}")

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


def _find_fonts_xml(module_root: Path) -> Path:
    """Locate the single fonts.xml file to hook a fallback family into."""
    direct = module_root / "fonts.xml"
    candidates = [direct] if direct.is_file() else []
    if not candidates:
        candidates = sorted(p for p in module_root.rglob("fonts.xml") if p.is_file())
    if not candidates:
        raise FileNotFoundError(
            "未找到可挂载的 fonts.xml，无法注册独立 CJK fallback 字体。"
            "请确认 MFGA 基准包含 fonts.xml，或改用合并补缺方案。"
        )
    if len(candidates) > 1:
        raise ValueError(
            "发现多个 fonts.xml，无法确定安全挂载点："
            + ", ".join(str(p.relative_to(module_root)) for p in candidates)
        )
    return candidates[0]


def add_fallback_family_to_fonts_xml(
    module_root: Path,
    font_filename: str = "CustomCJK-Fallback.ttf",
    lang: str = "zh",
) -> Dict[str, object]:
    """Append a <family> node for a standalone fallback font to the end of fonts.xml.

    The node is appended right before </familyset> so Android's font matching
    tries it only after all main families. The edited file is parsed again with
    xml.etree.ElementTree to guarantee it stays well-formed.
    """
    xml_path = _find_fonts_xml(module_root)
    text = xml_path.read_text(encoding="utf-8")
    rel = str(xml_path.relative_to(module_root))

    if font_filename in text:
        return {"fonts_xml": rel, "inserted": False, "reason": "already-present"}

    root = ET.parse(str(xml_path)).getroot()
    if not root.tag.endswith("familyset"):
        raise ValueError(f"fonts.xml 根节点不是 familyset: {root.tag}")

    matches = list(re.finditer(r"</\s*familyset\s*>", text))
    if not matches:
        raise ValueError("fonts.xml 中未找到 </familyset> 结束标签")

    node = (
        "    <!-- Custom CJK fallback: only fills codepoints missing from main fonts -->\n"
        f'    <family lang="{xml_escape(lang)}">\n'
        f'        <font weight="400" style="normal">{xml_escape(font_filename)}</font>\n'
        "    </family>\n"
    )
    m = matches[-1]
    xml_path.write_text(text[: m.start()] + node + text[m.start() :], encoding="utf-8")

    ET.parse(str(xml_path))
    return {"fonts_xml": rel, "inserted": True, "font": font_filename}


def inject_fonts_and_pack(
    mfga_zip: Path,
    built_fonts_dir: Path,
    output_zip: Path,
    work_dir: Path,
    module_name: Optional[str] = None,
    keep_update_json: bool = False,
    fallback_font: Optional[Path] = None,
    fallback_filename: str = "CustomCJK-Fallback.ttf",
    module_description: Optional[str] = None,
    mono_layer: Optional[Dict[str, object]] = None,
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

    fallback_result: Optional[Dict[str, object]] = None
    if fallback_font is not None:
        fb_dst = target_font_dir / fallback_filename
        shutil.copy2(fallback_font, fb_dst)
        fallback_result = add_fallback_family_to_fonts_xml(module_root, fallback_filename)
        fallback_result["file"] = str(fb_dst.relative_to(module_root))

    mono_result: Optional[Dict[str, object]] = None
    if mono_layer is not None:
        mono_installed, mono_vf_installed = _install_layer_files(
            mono_layer, target_font_dir, module_root
        )
        mono_xml = patch_fonts_xml_for_mono(module_root, mono_layer)
        mono_result = {
            **mono_xml,
            "installed_files": mono_installed,
            "installed_vf_files": mono_vf_installed,
        }

    prop_meta = patch_module_prop(
        module_root,
        module_name=module_name,
        keep_update_json=keep_update_json,
        module_description=module_description,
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
        "fallback": fallback_result,
        "monospace": mono_result,
        "xml_validated": xml_checked,
        "module_prop": prop_meta,
    }


def _format_axis_value(val: float) -> str:
    if abs(val - round(val)) < 1e-6:
        return str(int(round(val)))
    return f"{val:.2f}".rstrip("0").rstrip(".")


def _render_vf_family_xml(
    open_tag: str,
    filename: str,
    min_wght: float,
    max_wght: float,
    indent: str = "    ",
) -> str:
    lines = [f"{indent}{open_tag}"]
    fn = xml_escape(filename)
    for w in TARGET_WEIGHTS:
        clamped = max(float(min_wght), min(float(max_wght), float(w)))
        lines.append(f'{indent}    <font weight="{w}" style="normal">{fn}')
        lines.append(f'{indent}        <axis tag="wght" stylevalue="{_format_axis_value(clamped)}" />')
        lines.append(f"{indent}    </font>")
    lines.append(f"{indent}</family>")
    return "\n".join(lines)


def _render_layer_font_entries(
    layer: Dict[str, object],
    *,
    style: str,
    indent: str = "    ",
) -> List[str]:
    entries: List[str] = []
    if layer.get("kind", "vf") == "vf":
        fn = xml_escape(str(layer["filename"]))
        min_wght = float(layer["min_wght"])
        max_wght = float(layer["max_wght"])
        for w in TARGET_WEIGHTS:
            clamped = max(min_wght, min(max_wght, float(w)))
            entries.append(f'{indent}    <font weight="{w}" style="{style}">{fn}')
            entries.append(f'{indent}        <axis tag="wght" stylevalue="{_format_axis_value(clamped)}" />')
            entries.append(f"{indent}    </font>")
    else:
        weight_map = layer["weight_map"]
        for w in TARGET_WEIGHTS:
            fn = xml_escape(str(weight_map[w]))
            entries.append(f'{indent}    <font weight="{w}" style="{style}">{fn}</font>')
    return entries


def _render_layer_family_xml(
    open_tag: str,
    layer: Dict[str, object],
    indent: str = "    ",
) -> str:
    lines = [f"{indent}{open_tag}"]
    lines.extend(_render_layer_font_entries(layer, style="normal", indent=indent))
    italic_layer = layer.get("italic")
    if isinstance(italic_layer, dict):
        lines.extend(_render_layer_font_entries(italic_layer, style="italic", indent=indent))
    lines.append(f"{indent}</family>")
    return "\n".join(lines)


def _install_layer_files(
    layer: Dict[str, object],
    target_font_dir: Path,
    module_root: Path,
) -> Tuple[List[str], List[str]]:
    """Validate and copy a layer's normal (and optional italic) font files into target_font_dir."""
    installed: List[str] = []
    installed_vf: List[str] = []
    if layer.get("kind", "vf") == "vf":
        src = Path(layer["path"])
        fname = str(layer["filename"])
        if not src.is_file():
            raise FileNotFoundError(f"Missing generated VF font: {src}")
        with TTFont(str(src), lazy=True) as f:
            if "cmap" not in f or "head" not in f or "fvar" not in f:
                raise ValueError(f"Invalid variable font tables in {src}")
        dst = target_font_dir / fname
        shutil.copy2(src, dst)
        rel_str = str(dst.relative_to(module_root))
        installed.append(rel_str)
        installed_vf.append(rel_str)
    else:
        for item in layer.get("files", []):
            src = Path(item["path"])
            fname = str(item["filename"])
            if not src.is_file():
                raise FileNotFoundError(f"Missing generated static layer font: {src}")
            with TTFont(str(src), lazy=True) as f:
                if "cmap" not in f or "head" not in f:
                    raise ValueError(f"Invalid font tables in {src}")
            dst = target_font_dir / fname
            shutil.copy2(src, dst)
            installed.append(str(dst.relative_to(module_root)))

    italic_layer = layer.get("italic")
    if isinstance(italic_layer, dict):
        it_inst, it_vf = _install_layer_files(italic_layer, target_font_dir, module_root)
        installed.extend(it_inst)
        installed_vf.extend(it_vf)
    return installed, installed_vf


def _collect_layer_filenames(layer: Dict[str, object]) -> List[str]:
    names: List[str] = []
    if layer.get("kind", "vf") == "vf":
        names.append(str(layer["filename"]))
    else:
        names.extend(str(f["filename"]) for f in layer.get("files", []))
    italic_layer = layer.get("italic")
    if isinstance(italic_layer, dict):
        names.extend(_collect_layer_filenames(italic_layer))
    return names


def patch_fonts_xml_for_mono(
    module_root: Path,
    mono_layer: Dict[str, object],
) -> Dict[str, object]:
    """Replace <family name='monospace'> (or append before </familyset>) without touching serif-monospace."""
    xml_path = _find_fonts_xml(module_root)
    text = xml_path.read_text(encoding="utf-8")
    rel = str(xml_path.relative_to(module_root))

    mono_re = re.compile(
        r'(?P<indent>[ \t]*)<family\b[^>]*\bname\s*=\s*"monospace"[^>]*>[\s\S]*?</family>'
    )
    match = mono_re.search(text)
    if match:
        indent = match.group("indent")
        replacement = _render_layer_family_xml('<family name="monospace">', mono_layer, indent=indent)
        new_text = text[: match.start()] + replacement + text[match.end() :]
        action = "replaced"
    else:
        end_matches = list(re.finditer(r"</\s*familyset\s*>", text))
        if not end_matches:
            raise ValueError("fonts.xml 中未找到 </familyset> 结束标签")
        m_end = end_matches[-1]
        node = _render_layer_family_xml('<family name="monospace">', mono_layer, indent="    ") + "\n"
        new_text = text[: m_end.start()] + node + text[m_end.start() :]
        action = "appended"

    xml_path.write_text(new_text, encoding="utf-8")
    ET.parse(str(xml_path))
    return {
        "fonts_xml": rel,
        "action": action,
        "layers": _collect_layer_filenames(mono_layer),
    }


def patch_fonts_xml_for_layers(
    module_root: Path,
    layers: List[Dict[str, object]],
    replace_cjk: bool = True,
) -> Dict[str, object]:
    """Rewrite static 100..900.ttf <family> blocks in fonts.xml to mount VF and/or static layers."""
    if not layers:
        raise ValueError("layers must not be empty.")
    xml_path = _find_fonts_xml(module_root)
    text = xml_path.read_text(encoding="utf-8")
    rel = str(xml_path.relative_to(module_root))

    family_re = re.compile(r"(?P<indent>[ \t]*)(?P<open><family\b[^>]*>)(?P<body>[\s\S]*?)</family>")
    font_re = re.compile(r"<font\b[^>]*>([^<]*)</font>")
    static_name_re = re.compile(r"^[1-9]00\.ttf$")

    cjk_layer = next((layer for layer in layers if layer.get("role") == "cjk"), layers[-1])
    rewritten = 0
    prepended = False

    def _replace_block(match: re.Match[str]) -> str:
        nonlocal rewritten, prepended
        indent = match.group("indent")
        open_tag = match.group("open")
        body = match.group("body")
        fonts = font_re.findall(body)
        if not fonts or not all(static_name_re.match(f.strip()) for f in fonts):
            return match.group(0)

        is_tagged = bool(re.search(r'\b(?:name|lang)\s*=', open_tag))
        if replace_cjk:
            rewritten += 1
            if not is_tagged:
                return "\n".join(
                    _render_layer_family_xml("<family>", layer, indent=indent)
                    for layer in layers
                )
            return _render_layer_family_xml(open_tag, cjk_layer, indent=indent)

        if not is_tagged and not prepended:
            prepended = True
            rewritten += 1
            prefix = "\n".join(
                _render_layer_family_xml("<family>", layer, indent=indent)
                for layer in layers
            )
            return prefix + "\n" + match.group(0)
        return match.group(0)

    new_text = family_re.sub(_replace_block, text)
    if rewritten == 0:
        raise ValueError(f"未在 {rel} 中找到可改写的 100.ttf–900.ttf <family> 块。")

    xml_path.write_text(new_text, encoding="utf-8")
    ET.parse(str(xml_path))
    layer_names: List[str] = []
    for layer in layers:
        layer_names.extend(_collect_layer_filenames(layer))
    return {
        "fonts_xml": rel,
        "blocks_rewritten": rewritten,
        "replace_cjk": replace_cjk,
        "layers": layer_names,
    }


def patch_fonts_xml_for_vf(
    module_root: Path,
    vf_layers: List[Dict[str, object]],
    replace_cjk: bool = True,
) -> Dict[str, object]:
    """Rewrite static 100..900.ttf <family> blocks in fonts.xml to mount true Variable Fonts."""
    return patch_fonts_xml_for_layers(module_root, vf_layers, replace_cjk=replace_cjk)


def inject_layered_fonts_and_pack(
    mfga_zip: Path,
    layers: List[Dict[str, object]],
    output_zip: Path,
    work_dir: Path,
    module_name: Optional[str] = None,
    keep_update_json: bool = False,
    fallback_font: Optional[Path] = None,
    fallback_filename: str = "CustomCJK-Fallback.ttf",
    replace_cjk: bool = True,
    module_description: Optional[str] = None,
    mono_layer: Optional[Dict[str, object]] = None,
) -> Dict[str, object]:
    """Extract MFGA base zip, install VF/static layers, rewrite fonts.xml, remove static weights, and pack."""
    extract_dir = work_dir / "mfga_unpacked"
    if extract_dir.exists():
        shutil.rmtree(extract_dir)
    extract_dir.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(mfga_zip, "r") as zf:
        zf.extractall(extract_dir)

    module_root = extract_dir
    if not (module_root / "module.prop").is_file():
        subdirs = [p for p in extract_dir.iterdir() if p.is_dir()]
        if len(subdirs) == 1 and (subdirs[0] / "module.prop").is_file():
            module_root = subdirs[0]

    target_font_dir = find_primary_font_dir(module_root)
    installed: List[str] = []
    installed_vf: List[str] = []
    for layer in layers:
        l_inst, l_vf = _install_layer_files(layer, target_font_dir, module_root)
        installed.extend(l_inst)
        installed_vf.extend(l_vf)

    removed_static: List[str] = []
    if replace_cjk:
        for w in TARGET_WEIGHTS:
            static_p = target_font_dir / f"{w}.ttf"
            if static_p.is_file():
                removed_static.append(str(static_p.relative_to(module_root)))
                static_p.unlink()

    xml_layer_report = patch_fonts_xml_for_layers(module_root, layers, replace_cjk=replace_cjk)

    mono_result: Optional[Dict[str, object]] = None
    if mono_layer is not None:
        m_inst, m_vf = _install_layer_files(mono_layer, target_font_dir, module_root)
        installed.extend(m_inst)
        installed_vf.extend(m_vf)
        mono_xml = patch_fonts_xml_for_mono(module_root, mono_layer)
        mono_result = {
            **mono_xml,
            "installed_files": m_inst,
            "installed_vf_files": m_vf,
        }

    fallback_result: Optional[Dict[str, object]] = None
    if fallback_font is not None:
        fb_dst = target_font_dir / fallback_filename
        shutil.copy2(fallback_font, fb_dst)
        fallback_result = add_fallback_family_to_fonts_xml(module_root, fallback_filename)
        fallback_result["file"] = str(fb_dst.relative_to(module_root))

    prop_meta = patch_module_prop(
        module_root,
        module_name=module_name,
        keep_update_json=keep_update_json,
        module_description=module_description,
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

    with zipfile.ZipFile(output_zip, "r") as zcheck:
        names = set(zcheck.namelist())
        if "module.prop" not in names:
            raise RuntimeError("Packaged zip is missing top-level module.prop!")

    return {
        "output_zip": str(output_zip),
        "target_font_dir": str(target_font_dir.relative_to(module_root)),
        "installed_files": installed,
        "installed_vf_files": installed_vf,
        "removed_static_files": removed_static,
        "fonts_xml_vf_patch": xml_layer_report,
        "fallback": fallback_result,
        "monospace": mono_result,
        "xml_validated": xml_checked,
        "module_prop": prop_meta,
    }


def inject_vf_fonts_and_pack(
    mfga_zip: Path,
    vf_layers: List[Dict[str, object]],
    output_zip: Path,
    work_dir: Path,
    module_name: Optional[str] = None,
    keep_update_json: bool = False,
    fallback_font: Optional[Path] = None,
    fallback_filename: str = "CustomCJK-Fallback.ttf",
    replace_cjk: bool = True,
    module_description: Optional[str] = None,
) -> Dict[str, object]:
    """Backward-compatible wrapper for injecting true Variable Font layers."""
    return inject_layered_fonts_and_pack(
        mfga_zip=mfga_zip,
        layers=vf_layers,
        output_zip=output_zip,
        work_dir=work_dir,
        module_name=module_name,
        keep_update_json=keep_update_json,
        fallback_font=fallback_font,
        fallback_filename=fallback_filename,
        replace_cjk=replace_cjk,
        module_description=module_description,
    )


def slugify_name(name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-")
    return slug or "MFGA-Custom"
