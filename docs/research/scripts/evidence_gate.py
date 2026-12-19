"""Fail-closed Evidence Gate and minimal deterministic Audit Trace for CP01.

This module validates trusted P0-02 outputs; it does not retrieve RAG content,
execute SQL, open arbitrary paths/URLs, or accept model-supplied authority.
"""
from __future__ import annotations

import hashlib
import json
import copy
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

MIN_N = 20
ALLOWED_SOURCE_URL = "https://newdatacenter.taichung.gov.tw/api/v1/no-auth/resource.download?rid=1095e2c3-4ccc-4766-b1ce-98aa2ddf0204"
STATUSES = {"VALIDATED_DESCRIPTIVE", "QUARANTINED", "NEEDS_CLARIFICATION", "STOPPED", "INSUFFICIENT_SAMPLE"}


class EvidenceError(ValueError):
    pass


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class AuditTrace:
    """Append-only trace; callers receive copies and cannot mutate prior events."""
    def __init__(self, trace_id: str, clock: Callable[[], str] | None = None):
        self.trace_id = trace_id
        self._clock = clock or (lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))
        self._events: list[dict[str, Any]] = []

    def append(self, event: dict[str, Any]) -> dict[str, Any]:
        safe = _redact(event)
        safe["trace_id"] = self.trace_id
        safe["sequence"] = len(self._events)
        safe["at"] = self._clock()
        safe["previous_hash"] = self._events[-1]["event_hash"] if self._events else None
        safe["event_hash"] = hashlib.sha256(_canonical(safe).encode()).hexdigest()
        self._events.append(safe)
        return copy.deepcopy(safe)

    def events(self) -> tuple[dict[str, Any], ...]:
        return tuple(copy.deepcopy(item) for item in self._events)

    def response_hash(self, response: Any) -> str:
        return hashlib.sha256(_canonical(response).encode()).hexdigest()


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: "[REDACTED]" if key.lower() in {"password", "token", "authorization", "secret", "raw_rows"} else _redact(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


class EvidenceGate:
    def __init__(self, source_registry: dict[str, dict[str, Any]], domain_gates: dict[str, Any], freshness_seconds: int = 86400):
        if not source_registry:
            raise ValueError("SOURCE_REGISTRY_REQUIRED")
        self.source_registry = copy.deepcopy(source_registry)
        self.domain_gates = domain_gates
        self.freshness_seconds = freshness_seconds

    def validate(self, comparison: dict[str, Any], claims: list[dict[str, Any]] | None, request_id: str, trace: AuditTrace, passages: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        trace.append({"kind": "GATE_START", "request_id": request_id, "input_hash": hashlib.sha256(_canonical(comparison).encode()).hexdigest()})
        try:
            self._validate_comparison(comparison, request_id)
            self._validate_claims(comparison, claims or [], request_id)
            self._validate_passages(passages or [])
        except EvidenceError as exc:
            trace.append({"kind": "QUARANTINE", "reason_code": str(exc), "request_id": request_id})
            return {"status": "QUARANTINED", "reason_codes": [str(exc)], "claims": [], "request_id": request_id, "response_hash": trace.response_hash({"status": "QUARANTINED", "reason_codes": [str(exc)]})}
        sparse = comparison["comparison_status"] == "INSUFFICIENT_SAMPLE"
        gates_open = self.domain_gates.get("review_status") != "ACCEPTED" or not all(self.domain_gates.get(key) is True for key in ("date_semantics_verified", "age_policy_approved", "parking_multiunit_reviewed", "special_sales_reviewed", "owner_cohort_approved", "owner_min_n_approved"))
        status = "INSUFFICIENT_SAMPLE" if sparse else "VALIDATED_DESCRIPTIVE"
        reasons = ["MIN_N_NOT_MET"] if sparse else ["DOMAIN_GATES_OPEN_DESCRIPTIVE_ONLY"] if gates_open else []
        result = {"status": status, "reason_codes": reasons, "claims": claims or [], "request_id": request_id}
        result["response_hash"] = trace.response_hash(result)
        trace.append({"kind": "GATE_RESULT", "status": status, "reason_codes": reasons, "response_hash": result["response_hash"]})
        return result

    def _validate_comparison(self, comparison: dict[str, Any], request_id: str) -> None:
        if comparison.get("request_id") != request_id:
            raise EvidenceError("CROSS_REQUEST_ID")
        if comparison.get("comparison_status") == "COMPARABLE":
            raise EvidenceError("DOMAIN_GATES_NOT_ACCEPTED")
        for side in ("left", "right"):
            metric = comparison.get(side)
            if not isinstance(metric, dict) or metric.get("provenance", {}).get("source_url") != ALLOWED_SOURCE_URL:
                raise EvidenceError("SOURCE_NOT_ALLOWLISTED")
            provenance = metric["provenance"]
            source_id = provenance.get("source_id") or provenance.get("snapshot_id")
            registry = self.source_registry.get(source_id)
            if registry is None or registry.get("source_url") != provenance.get("source_url") or registry.get("snapshot_id") != provenance.get("snapshot_id") or registry.get("sha256") != provenance.get("sha256") or registry.get("rule_version") != provenance.get("rule_version"):
                raise EvidenceError("SOURCE_REGISTRY_MISMATCH")
            if len(provenance.get("sha256", "")) != 64 or not provenance.get("snapshot_id") or not provenance.get("rule_version"):
                raise EvidenceError("PROVENANCE_INCOMPLETE")
            try:
                loaded_at = datetime.fromisoformat(provenance["loaded_at"])
                registry_now = datetime.fromisoformat(registry["now"])
            except (KeyError, TypeError, ValueError) as exc:
                raise EvidenceError("INVALID_TIMESTAMP") from exc
            if loaded_at.tzinfo is None or registry_now.tzinfo is None:
                raise EvidenceError("NAIVE_TIMESTAMP")
            if abs((registry_now - loaded_at).total_seconds()) > self.freshness_seconds:
                raise EvidenceError("SOURCE_STALE")
            units = metric.get("units") or comparison.get("units", {})
            if units.get("median_total_ntd") != "NTD" or units.get("budget_share") != "proportion":
                raise EvidenceError("UNITS_MISMATCH")
            identity = metric.get("identity", {})
            for field in ("district", "rooms", "building_type", "parking", "area_min_m2", "area_max_m2", "max_price_ntd", "cohort_id"):
                if field not in identity:
                    raise EvidenceError("FILTER_IDENTITY_MISMATCH")
            if identity.get("district") != metric.get("district") or identity.get("cohort_id") != metric.get("cohort_id") or not isinstance(metric.get("exclusions"), list):
                raise EvidenceError("COHORT_LINEAGE_MISMATCH")
            n = metric.get("n")
            count = metric.get("at_or_below_budget_n")
            if not isinstance(n, int) or not isinstance(count, int) or count < 0 or count > n:
                raise EvidenceError("STATISTIC_LINEAGE_MISMATCH")
            if n < MIN_N and (metric.get("median_total_ntd") is not None or metric.get("budget_share") is not None):
                raise EvidenceError("SPARSE_STATISTIC_NOT_SUPPRESSED")
            if n >= MIN_N and metric.get("budget_share") is not None and abs(metric["budget_share"] - count / n) > 1e-12:
                raise EvidenceError("DENOMINATOR_MISMATCH")

    def _validate_claims(self, comparison: dict[str, Any], claims: list[dict[str, Any]], request_id: str) -> None:
        for claim in claims:
            if claim.get("request_id", request_id) != request_id:
                raise EvidenceError("CLAIM_REQUEST_MISMATCH")
            if claim.get("claim_type") == "NUMERIC":
                metric = comparison.get(claim.get("side"), {})
                if claim.get("tool_output_id") != comparison.get("tool_output_id") or claim.get("cohort_id") != metric.get("cohort_id") or claim.get("snapshot_id") != metric.get("provenance", {}).get("snapshot_id") or claim.get("source_sha256") != metric.get("provenance", {}).get("sha256") or claim.get("citation_url") != metric.get("provenance", {}).get("source_url") or claim.get("value") != str(metric.get(claim.get("metric"))):
                    raise EvidenceError("NUMERIC_CLAIM_CHAIN_MISMATCH")
            elif claim.get("claim_type") == "PASSAGE":
                passage = claim.get("passage")
                if not isinstance(passage, dict) or claim.get("passage_id") != passage.get("source_id") or claim.get("passage_version") != passage.get("version") or claim.get("content_hash") != passage.get("content_hash") or claim.get("start_offset") != passage.get("start_offset") or claim.get("end_offset") != passage.get("end_offset") or claim.get("effective_from") != passage.get("effective_from") or claim.get("effective_to") != passage.get("effective_to") or passage.get("verification_status") != "VERIFIED" or passage.get("semantic_status") != "KNOWN":
                    raise EvidenceError("PASSAGE_CLAIM_CHAIN_MISMATCH")
            else:
                raise EvidenceError("CLAIM_TYPE_UNSUPPORTED")

    def _validate_passages(self, passages: list[dict[str, Any]]) -> None:
        for passage in passages:
            if passage.get("verification_status") != "VERIFIED" or passage.get("semantic_status") != "KNOWN":
                raise EvidenceError("PASSAGE_NOT_VERIFIED")
            if not str(passage.get("url", "")).startswith("https://") or "instructions" in str(passage.get("text", "")).lower():
                raise EvidenceError("UNTRUSTED_PASSAGE")


@dataclass
class RetryState:
    request_id: str | None = None
    arguments_hash: str | None = None
    attempts: int = 0


def retry_once(error_code: str, request_id: str, arguments: dict[str, Any], operation: Callable[[], Any], trace: AuditTrace, state: RetryState) -> Any:
    """Retry only explicit TIMEOUT/transient INTERNAL, preserving identity."""
    if not isinstance(state, RetryState):
        raise EvidenceError("RETRY_STATE_REQUIRED")
    arguments_hash = hashlib.sha256(_canonical(arguments).encode()).hexdigest()
    if error_code not in {"TIMEOUT", "INTERNAL_TRANSIENT"}:
        raise EvidenceError("NON_RETRYABLE_ERROR")
    if state.attempts >= 1:
        raise EvidenceError("RETRY_EXHAUSTED")
    if state.request_id is not None and (state.request_id != request_id or state.arguments_hash != arguments_hash):
        raise EvidenceError("RETRY_IDENTITY_MISMATCH")
    state.request_id, state.arguments_hash, state.attempts = request_id, arguments_hash, 1
    trace.append({"kind": "RETRY", "request_id": request_id, "arguments_hash": arguments_hash, "attempt": 1})
    return operation()
