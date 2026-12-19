"""Typed, read-only loader and deterministic transaction query for P0-01.

The CSV path is an operator/server concern.  Model-facing callers provide only
the typed query arguments; raw rows, SQL and arbitrary paths are never exposed.
"""

from __future__ import annotations

import csv
import argparse
import hashlib
import io
import json
import math
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SOURCE_URL = "https://newdatacenter.taichung.gov.tw/api/v1/no-auth/resource.download?rid=1095e2c3-4ccc-4766-b1ce-98aa2ddf0204"
EXPECTED_SHA256 = "6efc5b049e1e64cf438ac36fd243ae7eb92a98ba851f5d8e0cf71134b6142eac"
EXPECTED_ROWS = 10638
EXPECTED_COLUMNS = 32
SNAPSHOT_ID = "taichung-115q3-sha256:" + EXPECTED_SHA256
RULE_VERSION = "comparison-screen-v0.2-proposed"
REQUIRED_COLUMNS = {
    "鄉鎮市區", "交易標的", "建物型態", "主要用途", "備註", "總價-元",
    "建物移轉總面積-平方公尺", "建物現況格局-房", "屋齡",
}
SPECIAL_REMARKS = ("預售屋", "特殊關係", "協議價購", "標讓售", "地清或未辦繼承")
BUILDING_TYPES = {"住宅大樓": "住宅大樓", "華廈": "華廈", "公寓": "公寓", "透天厝": "透天厝"}


class SnapshotError(ValueError):
    """A pinned snapshot failed an integrity or schema gate."""


class QueryError(ValueError):
    """A typed query failed validation."""


def _number(value: str) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _price(value: str) -> int | None:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+", value):
        return None
    parsed = int(value)
    return parsed if parsed > 0 else None


def _canonical_query(query: dict[str, Any]) -> str:
    return json.dumps(query, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class SnapshotLoader:
    """Load one approved snapshot and expose only validated records internally."""

    def __init__(self, path: str | Path, loaded_at: datetime | None = None) -> None:
        self.path = Path(path)
        raw = self.path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if digest != EXPECTED_SHA256:
            raise SnapshotError(f"SHA256_MISMATCH: {digest}")
        with io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            columns = [c.lstrip("\ufeff") for c in (reader.fieldnames or [])]
            if len(columns) != EXPECTED_COLUMNS or not REQUIRED_COLUMNS.issubset(columns):
                raise SnapshotError("SCHEMA_MISMATCH")
            self.rows = [{(k or "").lstrip("\ufeff"): v for k, v in row.items()} for row in reader]
        if len(self.rows) != EXPECTED_ROWS:
            raise SnapshotError(f"ROW_COUNT_MISMATCH: {len(self.rows)}")
        self.provenance = {
            "snapshot_id": SNAPSHOT_ID,
            "source_url": SOURCE_URL,
            "sha256": digest,
            "loaded_at": (loaded_at or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
            "rule_version": RULE_VERSION,
        }
        self._cohort_rows: dict[str, list[dict[str, str]]] = {}
        self._cohort_metadata: dict[str, dict[str, Any]] = {}

    def query_transactions(self, query: dict[str, Any]) -> dict[str, Any]:
        _validate_query(query)
        population = [row for row in self.rows if row["鄉鎮市區"] == query["district"]]
        stages: list[tuple[str, list[dict[str, str]], str]] = [("DISTRICT", population, "")]
        filters = [
            ("HOUSE_AND_LAND", lambda r: r["交易標的"].startswith("房地(土地+建物)"), "交易標的"),
            ("HIGHRISE", lambda r: r["建物型態"].startswith(query["building_type"]), "建物型態"),
            ("RESIDENTIAL_USE", lambda r: r["主要用途"] == "住家用", "主要用途"),
            ("SPECIAL_REMARK", lambda r: not any(t in r["備註"] for t in SPECIAL_REMARKS), "備註"),
            ("VALID_PRICE_AREA", lambda r: _price(r["總價-元"]) is not None and (_number(r["建物移轉總面積-平方公尺"]) or 0) > 0, "總價-元"),
            ("PRICE_CEILING", lambda r: (_price(r["總價-元"]) or 0) <= query["max_price_ntd"], "總價-元"),
            ("THREE_ROOMS", lambda r: r["建物現況格局-房"] == str(query["rooms"]), "建物現況格局-房"),
            ("PARKING_INCLUDED", lambda r: r["交易標的"] == ("房地(土地+建物)+車位" if query["parking"] == "with" else "房地(土地+建物)"), "交易標的"),
            ("AREA_BAND", lambda r: query["area_min_m2"] <= (_number(r["建物移轉總面積-平方公尺"]) or -1) <= query["area_max_m2"], "建物移轉總面積-平方公尺"),
        ]
        current = population
        exclusions = []
        for code, predicate, _field in filters:
            next_rows = [row for row in current if predicate(row)]
            exclusions.append({"code": code, "count": len(current) - len(next_rows)})
            current = next_rows
        cohort_key = hashlib.sha256((SNAPSHOT_ID + "|" + _canonical_query(query)).encode()).hexdigest()[:24]
        cohort_id = "cohort-" + cohort_key
        if not hasattr(self, "_cohort_rows"):
            self._cohort_rows = {}
        if not hasattr(self, "_cohort_metadata"):
            self._cohort_metadata = {}
        self._cohort_rows[cohort_id] = list(current)
        now = datetime.fromisoformat(self.provenance["loaded_at"])
        result = {
            "cohort_id": cohort_id,
            "district": query["district"], "rooms": query["rooms"],
            "building_type": BUILDING_TYPES[query["building_type"]], "parking": query["parking"],
            "area_min_m2": query["area_min_m2"], "area_max_m2": query["area_max_m2"],
            "max_price_ntd": query["max_price_ntd"],
            "n": len(current), "exclusions": exclusions,
            "unknown_n": sum(not bool(row["備註"]) for row in current),
            "provenance": dict(self.provenance), "request_id": query["request_id"],
            "input_population_n": len(population),
            "expires_at": (now + timedelta(hours=24)).isoformat(timespec="seconds"),
            "status": "DESCRIPTIVE_ONLY",
        }
        self._cohort_metadata[cohort_id] = result
        return result


def _validate_query(query: dict[str, Any]) -> None:
    required = {"district", "rooms", "building_type", "parking", "area_min_m2", "area_max_m2", "max_price_ntd", "request_id"}
    if set(query) != required:
        raise QueryError("INVALID_INPUT_FIELDS")
    if not isinstance(query["district"], str) or not query["district"]:
        raise QueryError("INVALID_DISTRICT")
    if not isinstance(query["request_id"], str) or not query["request_id"]:
        raise QueryError("INVALID_REQUEST_ID")
    if not isinstance(query["rooms"], int) or isinstance(query["rooms"], bool) or query["rooms"] < 0:
        raise QueryError("INVALID_ROOMS")
    if query["building_type"] not in BUILDING_TYPES:
        raise QueryError("INVALID_BUILDING_TYPE")
    if query["parking"] not in {"with", "without"}:
        raise QueryError("INVALID_PARKING")
    if not all(isinstance(query[key], (int, float)) and not isinstance(query[key], bool) and math.isfinite(query[key]) and query[key] > 0 for key in ("area_min_m2", "area_max_m2")):
        raise QueryError("INVALID_AREA")
    if query["area_min_m2"] > query["area_max_m2"]:
        raise QueryError("AREA_RANGE_INVERTED")
    if not isinstance(query["max_price_ntd"], int) or isinstance(query["max_price_ntd"], bool) or query["max_price_ntd"] < 1:
        raise QueryError("INVALID_PRICE_CEILING")


def query_transactions(loader: SnapshotLoader, query: dict[str, Any]) -> dict[str, Any]:
    """Model-facing typed entry point; loader owns the approved source path."""
    return loader.query_transactions(query)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the typed read-only query_transactions tool.")
    parser.add_argument("snapshot", type=Path, help="Operator-supplied approved snapshot path")
    parser.add_argument("--district", required=True)
    parser.add_argument("--rooms", required=True, type=int)
    parser.add_argument("--building-type", required=True, choices=sorted(BUILDING_TYPES))
    parser.add_argument("--parking", required=True, choices=("with", "without"))
    parser.add_argument("--area-min-m2", required=True, type=float)
    parser.add_argument("--area-max-m2", required=True, type=float)
    parser.add_argument("--max-price-ntd", required=True, type=int)
    parser.add_argument("--request-id", required=True)
    args = parser.parse_args()
    query = {"district": args.district, "rooms": args.rooms, "building_type": args.building_type,
             "parking": args.parking, "area_min_m2": args.area_min_m2,
             "area_max_m2": args.area_max_m2, "max_price_ntd": args.max_price_ntd,
             "request_id": args.request_id}
    print(json.dumps(query_transactions(SnapshotLoader(args.snapshot), query), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
