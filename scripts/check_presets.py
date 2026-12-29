#!/usr/bin/env python3
"""Check preset font download URLs and GitHub Releases latest asset rules."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from mfga_pack import (
    RETRYABLE_HTTP_STATUSES,
    resolve_github_release_asset,
    resolve_mfga_download_url,
)

ZIP_MAGICS = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
FONT_MAGICS = (b"\x00\x01\x00\x00", b"OTTO", b"true", b"ttcf")


def _probe_headers(url: str, *, include_range: bool) -> Dict[str, str]:
    headers = {"User-Agent": "mfga-font-builder/1.0"}
    if include_range:
        headers["Range"] = "bytes=0-3"
    gh_token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    host = (urlparse(url).hostname or "").lower()
    if gh_token and host == "api.github.com":
        headers["Authorization"] = f"Bearer {gh_token}"
    return headers


def validate_magic_bytes(url: str, head: bytes) -> Tuple[bool, str]:
    """Validate leading bytes against the URL's file extension."""
    suffix = Path(url.split("?", 1)[0]).suffix.lower()
    prefix = head[:4]
    if suffix == ".zip":
        if any(prefix.startswith(magic) for magic in ZIP_MAGICS):
            return True, "zip"
        return False, "invalid-zip"
    if suffix in {".ttf", ".otf", ".ttc"}:
        if any(prefix.startswith(magic) for magic in FONT_MAGICS):
            return True, "font"
        return False, "invalid-font"
    return True, "unknown"


def _read_first_bytes(resp: requests.Response, size: int = 4) -> bytes:
    buf = bytearray()
    for chunk in resp.iter_content(chunk_size=size):
        if chunk:
            buf.extend(chunk)
            if len(buf) >= size:
                break
    return bytes(buf[:size])


def probe_url(
    url: str,
    timeout: int = 30,
    max_retries: int = 2,
    backoff_seconds: float = 1.0,
) -> Dict[str, object]:
    """Probe a download URL via Range GET (with HEAD fallback) and check magic bytes."""
    total_attempts = max(1, max_retries + 1)
    for attempt in range(1, total_attempts + 1):
        try:
            with requests.get(
                url,
                headers=_probe_headers(url, include_range=True),
                stream=True,
                timeout=timeout,
            ) as resp:
                status = int(resp.status_code)
                if status in {200, 206}:
                    head = _read_first_bytes(resp, 4)
                    magic_ok, kind = validate_magic_bytes(url, head)
                    return {
                        "ok": magic_ok,
                        "url": url,
                        "status": status,
                        "method": "GET-Range",
                        "kind": kind,
                        "error": None if magic_ok else f"unexpected magic bytes {head!r}",
                    }
                if status in {405, 416}:
                    head_resp = requests.head(
                        url,
                        headers=_probe_headers(url, include_range=False),
                        timeout=timeout,
                        allow_redirects=True,
                    )
                    head_status = int(head_resp.status_code)
                    ok = head_status == 200
                    return {
                        "ok": ok,
                        "url": url,
                        "status": head_status,
                        "method": "HEAD",
                        "kind": "head-only",
                        "error": None if ok else f"HEAD returned HTTP {head_status}",
                    }
                if status in RETRYABLE_HTTP_STATUSES and attempt < total_attempts:
                    delay = backoff_seconds * (2 ** (attempt - 1))
                    if delay > 0:
                        time.sleep(delay)
                    continue
                return {
                    "ok": False,
                    "url": url,
                    "status": status,
                    "method": "GET-Range",
                    "kind": "http-error",
                    "error": f"HTTP {status}",
                }
        except (
            requests.exceptions.ChunkedEncodingError,
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
        ) as exc:
            if attempt >= total_attempts:
                return {
                    "ok": False,
                    "url": url,
                    "status": None,
                    "method": "GET-Range",
                    "kind": "network-error",
                    "error": str(exc),
                }
            delay = backoff_seconds * (2 ** (attempt - 1))
            if delay > 0:
                time.sleep(delay)

    return {
        "ok": False,
        "url": url,
        "status": None,
        "method": "GET-Range",
        "kind": "unknown-error",
        "error": "probe exhausted retries",
    }


def _format_probe_cell(probe: Dict[str, object]) -> str:
    status = probe.get("status")
    kind = probe.get("kind")
    prefix = f"HTTP {status}" if status is not None else "ERR"
    if probe.get("ok"):
        return f"{prefix} ({kind})"
    err = probe.get("error") or kind
    return f"{prefix} FAIL: {err}"


def check_all_presets(
    presets_path: Path,
    *,
    check_mfga: bool = True,
    timeout: int = 30,
) -> Tuple[List[Dict[str, object]], bool]:
    """Check all font presets (and optionally MFGA latest-selfuse)."""
    presets = json.loads(presets_path.read_text(encoding="utf-8"))
    release_cache: Dict[str, dict] = {}
    rows: List[Dict[str, object]] = []
    all_ok = True

    for name, item in presets.items():
        pinned_url = str(item["url"])
        pinned_probe = probe_url(pinned_url, timeout=timeout)
        row_ok = bool(pinned_probe["ok"])
        notes: List[str] = []
        if not pinned_probe["ok"] and pinned_probe.get("error"):
            notes.append(f"pinned: {pinned_probe['error']}")

        repo = item.get("github_repo")
        asset_regex = item.get("asset_regex")
        latest_cell = "-"

        if repo and asset_regex:
            try:
                dl_url, tag, _asset_name = resolve_github_release_asset(
                    str(repo),
                    str(asset_regex),
                    timeout=timeout,
                    cache=release_cache,
                )
                if dl_url == pinned_url:
                    latest_cell = f"{tag} (same)"
                else:
                    latest_probe = probe_url(dl_url, timeout=timeout)
                    latest_cell = f"{tag}: {_format_probe_cell(latest_probe)}"
                    if latest_probe["ok"]:
                        notes.append(f"update available: {tag}")
                    else:
                        row_ok = False
                        notes.append(f"latest: {latest_probe.get('error')}")
            except Exception as exc:
                row_ok = False
                latest_cell = "resolve-error"
                notes.append(f"latest resolve: {exc}")

        if not row_ok:
            all_ok = False
        rows.append(
            {
                "name": name,
                "ok": row_ok,
                "pinned": _format_probe_cell(pinned_probe),
                "latest": latest_cell,
                "note": "; ".join(notes) if notes else "ok",
            }
        )

    if check_mfga:
        try:
            mfga_url, mfga_tag = resolve_mfga_download_url("latest-selfuse")
            mfga_probe = probe_url(mfga_url, timeout=timeout)
            row_ok = bool(mfga_probe["ok"])
            rows.append(
                {
                    "name": "mfga:latest-selfuse",
                    "ok": row_ok,
                    "pinned": "-",
                    "latest": f"{mfga_tag}: {_format_probe_cell(mfga_probe)}",
                    "note": "ok" if row_ok else str(mfga_probe.get("error")),
                }
            )
            if not row_ok:
                all_ok = False
        except Exception as exc:
            all_ok = False
            rows.append(
                {
                    "name": "mfga:latest-selfuse",
                    "ok": False,
                    "pinned": "-",
                    "latest": "resolve-error",
                    "note": str(exc),
                }
            )

    return rows, all_ok


def format_markdown_summary(rows: List[Dict[str, object]]) -> str:
    passed = sum(1 for row in rows if row.get("ok"))
    lines = [
        "### Font Preset Link Check",
        "",
        "| Preset | Status | Pinned / Direct | Latest Release | Note |",
        "| :--- | :---: | :--- | :--- | :--- |",
    ]
    for row in rows:
        status = "PASS" if row.get("ok") else "FAIL"
        lines.append(
            f"| `{row['name']}` | {status} | {row['pinned']} | {row['latest']} | {row['note']} |"
        )
    lines.extend(["", f"Passed: **{passed}/{len(rows)}**"])
    return "\n".join(lines) + "\n"


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Check reachability and file magic bytes of font preset URLs."
    )
    parser.add_argument(
        "--presets",
        default=str(REPO_ROOT / "presets" / "fonts.json"),
        help="Path to presets/fonts.json.",
    )
    parser.add_argument(
        "--skip-mfga",
        action="store_true",
        help="Skip checking upstream MFGA latest-selfuse release link.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=30,
        help="Per-request timeout in seconds.",
    )
    parser.add_argument(
        "--markdown-summary",
        default=None,
        help="Optional file path to append the Markdown summary table.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    rows, all_ok = check_all_presets(
        Path(args.presets),
        check_mfga=not args.skip_mfga,
        timeout=args.timeout,
    )
    summary = format_markdown_summary(rows)
    print(summary, end="")
    if args.markdown_summary:
        summary_path = Path(args.markdown_summary)
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(summary)
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
