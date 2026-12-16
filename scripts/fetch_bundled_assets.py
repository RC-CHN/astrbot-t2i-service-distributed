#!/usr/bin/env python3
"""Fetch and verify pinned public static assets bundled with t2i_service.

Run this script only when intentionally updating pinned template assets.
Each downloaded file is verified against its expected SHA-384 SRI digest where
specified by upstream templates and recorded in bundled_assets/manifest.json.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "src" / "t2i_service" / "render" / "bundled_assets"
CHROME_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) HeadlessChrome/139.0.0.0 Safari/537.36"
)

PINNED_ASSETS: list[dict[str, str | None]] = [
    {
        "url": "https://cdn.jsdelivr.net/npm/marked@16.4.2/lib/marked.umd.js",
        "path": "marked-16.4.2/marked.umd.js",
        "content_type": "application/javascript; charset=utf-8",
        "acao": "*",
        "expected_sri": "sha384-SIgPzdreGEWG7eadwygSU+kb05fTwy7pw+JvOJ2VwHUqxs9fwzuRzHol8lzPDkRl",
        "license": "MIT (markedjs/marked)",
    },
    {
        "url": "https://cdn.jsdelivr.net/npm/katex@0.16.10/dist/katex.min.js",
        "path": "katex-0.16.10/katex.min.js",
        "content_type": "application/javascript; charset=utf-8",
        "acao": "*",
        "expected_sri": "sha384-hIoBPJpTUs74ddyc4bFZSM1TVlQDA60VBbJS0oA934VSz82sBx1X7kSx2ATBDIyd",
        "license": "MIT (KaTeX/KaTeX)",
    },
    {
        "url": "https://cdn.jsdelivr.net/npm/katex@0.16.10/dist/contrib/auto-render.min.js",
        "path": "katex-0.16.10/auto-render.min.js",
        "content_type": "application/javascript; charset=utf-8",
        "acao": "*",
        "expected_sri": "sha384-43gviWU0YVjaDtb/GhzOouOXtZMP/7XUzwPTstBeZFe/+rCMvRwr4yROQP43s0Xk",
        "license": "MIT (KaTeX/KaTeX)",
    },
    {
        "url": "https://cdn.jsdelivr.net/npm/katex@0.16.10/dist/katex.min.css",
        "path": "katex-0.16.10/katex.min.css",
        "content_type": "text/css; charset=utf-8",
        "acao": "*",
        "expected_sri": "sha384-wcIxkf4k558AjM3Yz3BBFQUbk/zgIYC2R0QpeeYb+TwlBVMrlgLqwRjRtGZiK7ww",
        "license": "MIT (KaTeX/KaTeX)",
    },
    {
        "url": "https://cdn.jsdelivr.net/npm/misans@4.1.0/lib/Normal/MiSans-Regular.min.css",
        "path": "misans-4.1.0/MiSans-Regular.min.css",
        "content_type": "text/css; charset=utf-8",
        "acao": "*",
        "expected_sri": None,
        "license": "MiSans Font License (Xiaomi)",
    },
    {
        "url": "https://cdn.jsdelivr.net/npm/misans@4.1.0/lib/Normal/MiSans-Bold.min.css",
        "path": "misans-4.1.0/MiSans-Bold.min.css",
        "content_type": "text/css; charset=utf-8",
        "acao": "*",
        "expected_sri": None,
        "license": "MiSans Font License (Xiaomi)",
    },
    {
        "url": "https://fonts.googleapis.com/css2?family=Outfit:wght@400..700&display=swap",
        "path": "outfit/outfit.css",
        "content_type": "text/css; charset=utf-8",
        "acao": "*",
        "expected_sri": None,
        "license": "SIL OFL 1.1 (Outfit)",
    },
    {
        "url": "https://cf.s3.soulter.top/astrbot-logo.svg",
        "path": "astrbot/astrbot-logo.svg",
        "content_type": "image/svg+xml",
        "acao": None,
        "expected_sri": None,
        "license": "AstrBot",
    },
]


def _sri_sha384(data: bytes) -> str:
    return "sha384-" + base64.b64encode(hashlib.sha384(data).digest()).decode("ascii")


def _fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": CHROME_UA})
    with urllib.request.urlopen(req, timeout=20) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Unexpected HTTP {resp.status} for {url}")
        return resp.read()


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    entries: list[dict[str, object]] = []
    extra_fonts: list[dict[str, str | None]] = []

    def record(spec: dict[str, str | None]) -> bytes:
        url = str(spec["url"])
        rel = str(spec["path"])
        data = _fetch(url)
        sri = _sri_sha384(data)
        expected = spec.get("expected_sri")
        if expected and sri != expected:
            raise RuntimeError(f"SRI mismatch for {url}: expected {expected}, got {sri}")
        dest = OUT_DIR / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        headers: dict[str, str] = {"X-Content-Type-Options": "nosniff"}
        if spec.get("acao"):
            headers["Access-Control-Allow-Origin"] = str(spec["acao"])
        entries.append(
            {
                "url": url,
                "path": rel,
                "content_type": spec["content_type"],
                "headers": headers,
                "sha384": sri,
                "bytes": len(data),
                "license": spec["license"],
            }
        )
        print(f"OK {rel:48s} {len(data):8d} B  {sri[:22]}...")
        return data

    for spec in PINNED_ASSETS:
        data = record(spec)
        url = str(spec["url"])
        if url.endswith("katex.min.css"):
            woff2_paths = sorted(set(re.findall(r"fonts/[A-Za-z0-9_.-]+\.woff2", data.decode("utf-8"))))
            for rel_font in woff2_paths:
                extra_fonts.append(
                    {
                        "url": f"https://cdn.jsdelivr.net/npm/katex@0.16.10/dist/{rel_font}",
                        "path": f"katex-0.16.10/{rel_font}",
                        "content_type": "font/woff2",
                        "acao": "*",
                        "expected_sri": None,
                        "license": "MIT (KaTeX/KaTeX)",
                    }
                )
        elif "fonts.googleapis.com/css2?family=Outfit" in url:
            woff2_urls = sorted(set(re.findall(r"https://fonts\.gstatic\.com/[^)\"']+\.woff2", data.decode("utf-8"))))
            for font_url in woff2_urls:
                filename = font_url.rsplit("/", 1)[-1]
                extra_fonts.append(
                    {
                        "url": font_url,
                        "path": f"outfit/{filename}",
                        "content_type": "font/woff2",
                        "acao": "*",
                        "expected_sri": None,
                        "license": "SIL OFL 1.1 (Outfit)",
                    }
                )

    for spec in extra_fonts:
        record(spec)

    manifest = {"version": 1, "assets": entries}
    (OUT_DIR / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    total = sum(int(e["bytes"]) for e in entries)
    print(f"Wrote {len(entries)} bundled assets ({total / 1024:.1f} KiB) to {OUT_DIR}")


if __name__ == "__main__":
    main()
