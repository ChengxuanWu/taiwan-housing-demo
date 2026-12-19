"""Multi-release, SHA-256-verified Taichung snapshot loader (110-115 Q3).

Reads ``docs/research/evidence/stage1-taichung-110-115q3-manifest.json`` and
loads each release lazily on demand (fail-closed on SHA-256, column count, and
required-column checks). Strips double UTF-8 BOMs and uses composite keys
``(release_key, 編號)`` internally so per-file sequence numbers never collide.

Does NOT modify ``snapshot_loader.py`` (PR #49) or ``compare_housing_markets.py``
(PR #50). Cross-release rows are NEVER pooled into a single median; callers
compare districts within one explicitly selected ``release_key``.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from snapshot_loader import (
    BUILDING_TYPES,
    EXPECTED_COLUMNS,
    REQUIRED_COLUMNS,
    RULE_VERSION,
    SPECIAL_REMARKS,
    SnapshotError,
    _canonical_query,
    _number,
    _price,
    _validate_query,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_MANIFEST_PATH = REPO_ROOT / "docs" / "research" / "evidence" / "stage1-taichung-110-115q3-manifest.json"
DEFAULT_DATA_DIR = REPO_ROOT / "data" / "raw" / "taichung"

PINNED_CP01_RELEASE = "115q3"
DISPLAY_LABELS: dict[str, str] = {
    "115q3": "115 年 Q3（2026/07–09）",
    "115q2": "115 年 Q2（2026/04–06）",
    "115q1": "115 年 Q1（2026/01–03）",
    "114": "114 全年（2025）",
    "113": "113 全年（2024）",
    "112": "112 全年（2023）",
    "111": "111 全年（2022）",
    "110": "110 全年（2021）",
}
RELEASE_ORDER: tuple[str, ...] = ("115q3", "115q2", "115q1", "114", "113", "112", "111", "110")


class ReleaseLoader:
    """Single-release loader duck-type-compatible with ``SnapshotLoader``."""

    def __init__(self, release_meta: dict[str, Any], csv_path: Path, loaded_at: datetime | None = None) -> None:
        self.release_key: str = release_meta["release_key"]
        self.path = csv_path
        expected_sha = release_meta["sha256"]
        expected_rows = release_meta.get("rows")
        source_url = release_meta["url"]

        raw = self.path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if digest != expected_sha:
            raise SnapshotError(f"SHA256_MISMATCH ({self.release_key}): expected {expected_sha}, got {digest}")

        with io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            columns = [(c or "").lstrip("\ufeff").strip() for c in (reader.fieldnames or [])]
            if len(columns) != EXPECTED_COLUMNS or not REQUIRED_COLUMNS.issubset(columns):
                raise SnapshotError(f"SCHEMA_MISMATCH ({self.release_key})")
            self.rows: list[dict[str, str]] = []
            for row in reader:
                cleaned = {(k or "").lstrip("\ufeff").strip(): (v or "") for k, v in row.items()}
                cleaned["_composite_id"] = f"{self.release_key}:{cleaned.get('編號', '')}"
                self.rows.append(cleaned)

        if expected_rows is not None and len(self.rows) != int(expected_rows):
            raise SnapshotError(f"ROW_COUNT_MISMATCH ({self.release_key}): {len(self.rows)} != {expected_rows}")

        snapshot_id = f"taichung-{self.release_key}-sha256:{digest}"
        self.provenance: dict[str, Any] = {
            "release_key": self.release_key,
            "release_label": release_meta.get("release_label", self.release_key),
            "snapshot_id": snapshot_id,
            "source_url": source_url,
            "sha256": digest,
            "loaded_at": (loaded_at or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
            "rule_version": RULE_VERSION,
        }
        self._cohort_rows: dict[str, list[dict[str, str]]] = {}
        self._cohort_metadata: dict[str, dict[str, Any]] = {}

    def query_transactions(self, query: dict[str, Any]) -> dict[str, Any]:
        _validate_query(query)
        population = [row for row in self.rows if row["鄉鎮市區"] == query["district"]]
        filters = [
            ("HOUSE_AND_LAND", lambda r: r["交易標的"].startswith("房地(土地+建物)")),
            ("HIGHRISE", lambda r: r["建物型態"].startswith(query["building_type"])),
            ("RESIDENTIAL_USE", lambda r: r["主要用途"] == "住家用"),
            ("SPECIAL_REMARK", lambda r: not any(t in r["備註"] for t in SPECIAL_REMARKS)),
            ("VALID_PRICE_AREA", lambda r: _price(r["總價-元"]) is not None and (_number(r["建物移轉總面積-平方公尺"]) or 0) > 0),
            ("PRICE_CEILING", lambda r: (_price(r["總價-元"]) or 0) <= query["max_price_ntd"]),
            ("THREE_ROOMS", lambda r: r["建物現況格局-房"] == str(query["rooms"])),
            ("PARKING_INCLUDED", lambda r: r["交易標的"] == ("房地(土地+建物)+車位" if query["parking"] == "with" else "房地(土地+建物)")),
            ("AREA_BAND", lambda r: query["area_min_m2"] <= (_number(r["建物移轉總面積-平方公尺"]) or -1) <= query["area_max_m2"]),
        ]
        current = population
        exclusions: list[dict[str, Any]] = []
        for code, predicate in filters:
            next_rows = [row for row in current if predicate(row)]
            exclusions.append({"code": code, "count": len(current) - len(next_rows)})
            current = next_rows

        sid = self.provenance["snapshot_id"]
        cohort_key = hashlib.sha256((sid + "|" + _canonical_query(query)).encode()).hexdigest()[:24]
        cohort_id = "cohort-" + cohort_key
        self._cohort_rows[cohort_id] = list(current)
        now = datetime.fromisoformat(self.provenance["loaded_at"])
        result = {
            "cohort_id": cohort_id,
            "release_key": self.release_key,
            "district": query["district"],
            "rooms": query["rooms"],
            "building_type": BUILDING_TYPES[query["building_type"]],
            "parking": query["parking"],
            "area_min_m2": query["area_min_m2"],
            "area_max_m2": query["area_max_m2"],
            "max_price_ntd": query["max_price_ntd"],
            "n": len(current),
            "exclusions": exclusions,
            "unknown_n": sum(not bool(row["備註"]) for row in current),
            "provenance": dict(self.provenance),
            "request_id": query["request_id"],
            "input_population_n": len(population),
            "expires_at": (now + timedelta(hours=24)).isoformat(timespec="seconds"),
            "status": "DESCRIPTIVE_ONLY",
        }
        self._cohort_metadata[cohort_id] = result
        return result


class MultiReleaseManager:
    """Lazy, manifest-driven manager for Taichung 110-115 Q3 releases."""

    def __init__(
        self,
        manifest_path: str | Path | None = None,
        data_dir: str | Path | None = None,
    ) -> None:
        self.manifest_path = Path(manifest_path or DEFAULT_MANIFEST_PATH)
        self.data_dir = Path(data_dir or DEFAULT_DATA_DIR)
        self._meta_by_key: dict[str, dict[str, Any]] = {}
        self._cache: dict[str, ReleaseLoader] = {}
        self._errors: dict[str, str] = {}
        if self.manifest_path.is_file():
            doc = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            for res in doc.get("resources", []):
                key = res.get("release_key")
                if key:
                    self._meta_by_key[key] = res

    def list_releases(self) -> list[dict[str, Any]]:
        ordered_keys = [k for k in RELEASE_ORDER if k in self._meta_by_key] + [
            k for k in sorted(self._meta_by_key) if k not in RELEASE_ORDER
        ]
        out: list[dict[str, Any]] = []
        for key in ordered_keys:
            m = self._meta_by_key[key]
            local_path = self.data_dir / m["local_file"]
            date_fmt = "5 碼 YYYMM（無日）" if key in {"110", "111", "112"} else "7 碼 YYYMMDD（含日）"
            out.append({
                "release_key": key,
                "display_label": DISPLAY_LABELS.get(key, m.get("release_label", key)),
                "release_label": m.get("release_label", key),
                "rows": m.get("rows"),
                "bytes": m.get("bytes_read"),
                "sha256": m.get("sha256"),
                "available": local_path.is_file(),
                "loaded": key in self._cache,
                "cp01_gate_pinned": key == PINNED_CP01_RELEASE,
                "date_format_note": date_fmt,
                "error": self._errors.get(key),
            })
        return out

    def has_key(self, release_key: str) -> bool:
        return release_key in self._meta_by_key

    def get_loader(self, release_key: str) -> ReleaseLoader:
        if release_key not in self._meta_by_key:
            raise SnapshotError(f"UNKNOWN_RELEASE_KEY: {release_key}")
        if release_key in self._cache:
            return self._cache[release_key]
        meta = self._meta_by_key[release_key]
        local_path = self.data_dir / meta["local_file"]
        if not local_path.is_file():
            raise SnapshotError(f"RELEASE_FILE_MISSING: {meta['local_file']}")
        try:
            loader = ReleaseLoader(meta, local_path)
            self._cache[release_key] = loader
            self._errors.pop(release_key, None)
            return loader
        except Exception as exc:
            self._errors[release_key] = str(exc)
            raise
