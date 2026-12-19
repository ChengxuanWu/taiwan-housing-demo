"""Download official Taichung real-price CSVs listed in stage1 manifest during Docker build."""
from __future__ import annotations

import hashlib
import json
import os
import urllib.request
from pathlib import Path

MANIFEST = Path("docs/research/evidence/stage1-taichung-110-115q3-manifest.json")
OUT_DIR = Path("data/raw/taichung")
OUT_DIR.mkdir(parents=True, exist_ok=True)


def main() -> None:
    lite = os.environ.get("RENDER_LITE", "1").strip() == "1"
    allowed = {"115q1", "115q2", "115q3"} if lite else None
    m = json.loads(MANIFEST.read_text(encoding="utf-8"))
    for res in m.get("resources", []):
        rkey = res["release_key"]
        if allowed is not None and rkey not in allowed:
            continue
        url = res.get("url") or res.get("download_url") or res.get("source_url")
        dst = OUT_DIR / res["local_file"]
        if dst.is_file() and dst.stat().st_size > 1000:
            print(f"Already bundled {rkey} -> {dst.name} ({dst.stat().st_size:,} bytes)")
            continue
        if not url:
            continue
        print(f"Downloading {rkey} -> {dst.name} ...")
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Taiwan-Housing-Intelligence-Agent/0.3"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read()
            dst.write_bytes(raw)
            sha = hashlib.sha256(raw).hexdigest()
            ok = sha == res.get("sha256")
            print(f"  saved {len(raw):,} bytes (sha_match={ok})")
        except Exception as exc:
            print(f"  [warn] skipped {rkey}: {exc}")


if __name__ == "__main__":
    main()
