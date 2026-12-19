"""Deterministic descriptive comparison over trusted loader cohorts."""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any

from snapshot_loader import SnapshotLoader, _price

MIN_N = 20


class ComparisonError(ValueError):
    """A caller attempted an unsafe or incompatible comparison."""


def _quantile(values: list[int], fraction: float) -> int:
    ordered = sorted(values)
    index = (len(ordered) - 1) * fraction
    low = int(index)
    high = min(low + 1, len(ordered) - 1)
    return round(ordered[low] + (ordered[high] - ordered[low]) * (index - low))


class ComparisonService:
    def __init__(self, loader: SnapshotLoader) -> None:
        self.loader = loader
        self._cohorts: dict[str, dict[str, Any]] = {}

    def register(self, cohort: dict[str, Any]) -> str:
        cohort_id = cohort.get("cohort_id")
        canonical = self.loader._cohort_metadata.get(cohort_id)
        if not isinstance(cohort_id, str) or canonical is None:
            raise ComparisonError("UNKNOWN_COHORT_ID")
        identity_fields = ("district", "rooms", "building_type", "parking", "area_min_m2", "area_max_m2", "max_price_ntd", "n", "provenance", "request_id")
        if any(cohort.get(field) != canonical[field] for field in identity_fields):
            raise ComparisonError("TAMPERED_COHORT")
        self._cohorts[cohort_id] = canonical
        return cohort_id

    def compare(self, call: dict[str, Any]) -> dict[str, Any]:
        _validate_call(call)
        left = self._cohorts.get(call["left_cohort_id"])
        right = self._cohorts.get(call["right_cohort_id"])
        if left is None or right is None:
            raise ComparisonError("UNKNOWN_COHORT_ID")
        if left["request_id"] != call["request_id"] or right["request_id"] != call["request_id"]:
            raise ComparisonError("CROSS_REQUEST_COHORT")
        if call["budget_ntd"] > left["max_price_ntd"] or call["budget_ntd"] > right["max_price_ntd"]:
            raise ComparisonError("BUDGET_EXCEEDS_COHORT_CEILING")
        if left["cohort_id"] == right["cohort_id"] or left["district"] == right["district"]:
            raise ComparisonError("INCOMPARABLE_DISTRICT")
        fields = ("snapshot_id", "rule_version")
        if any(left["provenance"][f] != right["provenance"][f] for f in fields):
            raise ComparisonError("INCOMPARABLE_SNAPSHOT")
        for field in ("rooms", "building_type", "parking", "area_min_m2", "area_max_m2", "max_price_ntd"):
            if left[field] != right[field]:
                raise ComparisonError("INCOMPARABLE_" + field.upper())
        metrics = [self._metric(c, call["budget_ntd"]) for c in (left, right)]
        sparse = any(metric["n"] < MIN_N for metric in metrics)
        return {
            "left": metrics[0], "right": metrics[1],
            "comparison_status": "INSUFFICIENT_SAMPLE" if sparse else "DESCRIPTIVE_ONLY",
            "reason_codes": ["MIN_N_NOT_MET"] if sparse else ["DATE_SEMANTICS_UNKNOWN", "AGE_UNMATCHED"],
            "budget_ntd": call["budget_ntd"], "request_id": call["request_id"],
            "tool_output_id": "comparison-" + hashlib.sha256(json.dumps(call, sort_keys=True).encode()).hexdigest()[:24],
            "units": {"n": "records", "median_total_ntd": "NTD", "budget_ntd": "NTD", "budget_share": "proportion"},
            "limitations": ["DESCRIPTIVE_ONLY", "transaction_date_semantics_unknown", "age_not_matched", "no_ranking_or_financial_advice"],
        }

    def _metric(self, cohort: dict[str, Any], budget: int) -> dict[str, Any]:
        rows = self.loader._cohort_rows[cohort["cohort_id"]]
        prices = [_price(row["總價-元"]) for row in rows]
        prices = [p for p in prices if p is not None and math.isfinite(p)]
        n = len(prices)
        count = sum(price <= budget for price in prices)
        return {
            "n": n,
            "median_total_ntd": _quantile(prices, 0.5) if n >= MIN_N else None,
            "at_or_below_budget_n": count,
            "budget_share": count / n if n >= MIN_N else None,
            "provenance": dict(cohort["provenance"]),
            "cohort_id": cohort["cohort_id"], "district": cohort["district"],
            "exclusions": list(cohort["exclusions"]),
            "identity": {field: cohort[field] for field in ("district", "rooms", "building_type", "parking", "area_min_m2", "area_max_m2", "max_price_ntd", "cohort_id")},
        }


def _validate_call(call: dict[str, Any]) -> None:
    required = {"left_cohort_id", "right_cohort_id", "budget_ntd", "request_id"}
    if set(call) != required:
        raise ComparisonError("INVALID_INPUT")
    if not all(isinstance(call[key], str) and call[key] for key in ("left_cohort_id", "right_cohort_id", "request_id")):
        raise ComparisonError("INVALID_INPUT")
    if not isinstance(call["budget_ntd"], int) or isinstance(call["budget_ntd"], bool) or call["budget_ntd"] < 1:
        raise ComparisonError("INVALID_BUDGET")
