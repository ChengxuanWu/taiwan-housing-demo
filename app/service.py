"""Deterministic comparison service wrapping P0-01/P0-02 without duplicating logic."""
from __future__ import annotations

import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "docs" / "research" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from snapshot_loader import (  # noqa: E402
    BUILDING_TYPES,
    EXPECTED_COLUMNS,
    EXPECTED_ROWS,
    EXPECTED_SHA256,
    RULE_VERSION,
    SNAPSHOT_ID,
    SOURCE_URL,
    QueryError,
    SnapshotError,
    SnapshotLoader,
    _price,
    query_transactions,
)
from compare_housing_markets import (  # noqa: E402
    MIN_N,
    ComparisonError,
    ComparisonService,
    _quantile,
)
from evidence_gate import AuditTrace, EvidenceGate  # noqa: E402
from multi_release_loader import DISPLAY_LABELS, PINNED_CP01_RELEASE, MultiReleaseManager  # noqa: E402
from versioned_rag import RegistryError, VersionedEvidenceRegistry  # noqa: E402

from app.parser import TAICHUNG_DISTRICTS, check_unsupported_request, parse_explicit_query  # noqa: E402

TZ_TW = timezone(timedelta(hours=8))
MAX_CLARIFICATION_ROUNDS = 2
UNCAPPED_COHORT_CEILING_NTD = 10_000_000_000
DEFAULT_SNAPSHOT_PATH = REPO_ROOT / "data" / "raw" / "taichung" / "taichung-115q3-pinned.csv"
DEFAULT_GEOJSON_PATH = REPO_ROOT / "data" / "processed" / "gis" / "taichung-29-districts.geojson"
DEFAULT_RAG_PATH = REPO_ROOT / "data" / "processed" / "rag" / "rag-mvp-registry-sources.json"
DEFAULT_RAG_ALL_PATH = REPO_ROOT / "data" / "processed" / "rag" / "rag-all-registry-sources.json"
DEFAULT_DISTRICT_CONTEXT_PATH = REPO_ROOT / "docs" / "research" / "evidence" / "gis-g5-taichung-district-context.json"
DEFAULT_DOMAIN_GATES_PATH = REPO_ROOT / "docs" / "research" / "next-phase" / "DOMAIN-APPROVAL-GATES.json"
CATALOG_URL = "https://data.gov.tw/dataset/103038"

EXCLUSION_LABELS: dict[str, str] = {
    "HOUSE_AND_LAND": "非房地(土地+建物)交易",
    "HIGHRISE": "建物型態不符",
    "RESIDENTIAL_USE": "主要用途非住家用",
    "SPECIAL_REMARK": "備註含預售屋／特殊交易關鍵字",
    "VALID_PRICE_AREA": "總價或建物面積無效／缺漏",
    "PRICE_CEILING": "超過母體價格上限",
    "THREE_ROOMS": "房數不符",
    "PARKING_INCLUDED": "車位條件不符",
    "AREA_BAND": "登記移轉面積不在指定區間",
}

OPTIONAL_MODULES_STATUS: dict[str, dict[str, Any]] = {
    "gis": {
        "enabled": False,
        "status": "DEFERRED",
        "gate": "G5",
        "reason": "未填入座標或空間結果；去識別化快照無精確門牌座標，且各空間圖層授權與精度尚未核實。",
    },
    "ml_valuation": {
        "enabled": False,
        "status": "NOT_AVAILABLE",
        "gate": "G3",
        "reason": "未填入預測房價；單一快照對正式訓練為 NO-GO，待多期資料、日期語義與 target 核定。",
    },
    "xai_shap": {
        "enabled": False,
        "status": "NOT_AVAILABLE",
        "gate": "G3",
        "reason": "未填入 SHAP 歸因；須待預測模型通過評估後才可啟用，且僅作非因果模型歸因。",
    },
    "rag_evidence": {
        "enabled": False,
        "status": "NOT_CONNECTED",
        "gate": "G4",
        "reason": "版本化 RAG 登錄檔尚待 PR #54／#56 合併後接入；本頁引用來自鎖定快照 metadata。",
    },
}

DEFAULT_LIMITATIONS: list[str] = [
    "目前能力邊界為 DESCRIPTIVE_ONLY（僅描述既有鎖定快照樣本，非全區行情或個人化估價）。",
    "『民國年月』業務語義仍為 UNKNOWN，本比較未依交易日期篩選，亦不代表同期間成交量或市場趨勢。",
    "總價中位數／P25／P75 為「預算篩選前」母體樣本之統計；預算內筆數與比例以該母體為分母。",
    "『建物移轉總面積』為登記面積（非室內實際面積）；車位面積／價格拆算與屋齡分層尚未納入比對。",
    "備註空白不代表確認為一般正常交易（詳見各區 unknown_blank_remark_n 品質旗標）。",
    "本系統不提供市場排名、獲利保證或個人化法律、稅務、貸款與投資建議。",
]

E09_DEMO_PRESET: dict[str, Any] = {
    "label": "E09 固定篩選示範（非使用者偏好）",
    "note": "此為 DESIGN.md §2.3 既有描述性示範設定，須由使用者主動點擊載入，系統不會自動套用。",
    "districts": ["北屯區", "西屯區"],
    "rooms": 3,
    "building_type": "住宅大樓",
    "parking": "with",
    "area_min_m2": 90.0,
    "area_max_m2": 150.0,
    "budget_ntd": 15_000_000,
}


def _make_trace_id() -> str:
    return "trace-" + uuid.uuid4().hex[:16]


class HousingDashboardService:
    """Thread-safe-for-reads wrapper over a single pinned Taichung snapshot."""

    def __init__(
        self,
        snapshot_path: str | Path | None = None,
        geojson_path: str | Path | None = None,
        rag_path: str | Path | None = None,
        releases_manifest_path: str | Path | None = None,
        releases_data_dir: str | Path | None = None,
    ) -> None:
        env_path = os.environ.get("THIA_SNAPSHOT_CSV")
        self.snapshot_path = Path(snapshot_path or env_path or DEFAULT_SNAPSHOT_PATH)
        env_gj = os.environ.get("THIA_GEOJSON_PATH")
        self.geojson_path = Path(geojson_path or env_gj or DEFAULT_GEOJSON_PATH)
        env_rag = os.environ.get("THIA_RAG_REGISTRY_JSON")
        default_rag = DEFAULT_RAG_ALL_PATH if DEFAULT_RAG_ALL_PATH.is_file() else DEFAULT_RAG_PATH
        self.rag_path = Path(rag_path or env_rag or default_rag)
        self._district_context: dict[str, Any] | None = self._load_district_context()
        self._loader: SnapshotLoader | None = None
        self._load_error: str | None = None
        self._geojson: dict[str, Any] | None = None
        self._gis_error: str | None = None
        self._rag_registry: VersionedEvidenceRegistry | None = None
        self._rag_sources_index: list[dict[str, Any]] = []
        self._rag_error: str | None = None
        self._domain_gates: dict[str, Any] = self._load_domain_gates()
        self._multi = MultiReleaseManager(
            manifest_path=releases_manifest_path,
            data_dir=releases_data_dir or self.snapshot_path.parent,
        )
        self._try_load()
        self._try_load_geojson()
        self._try_load_rag()

    @staticmethod
    def _load_district_context() -> dict[str, Any] | None:
        if DEFAULT_DISTRICT_CONTEXT_PATH.is_file():
            try:
                return json.loads(DEFAULT_DISTRICT_CONTEXT_PATH.read_text(encoding="utf-8"))
            except Exception:
                return None
        return None

    @staticmethod
    def _load_domain_gates() -> dict[str, Any]:
        if DEFAULT_DOMAIN_GATES_PATH.is_file():
            try:
                return json.loads(DEFAULT_DOMAIN_GATES_PATH.read_text(encoding="utf-8"))
            except Exception:
                return {"review_status": "OPEN"}
        return {"review_status": "OPEN"}

    def _try_load_rag(self) -> None:
        if not self.rag_path.is_file():
            self._rag_registry = None
            self._rag_sources_index = []
            self._rag_error = f"RAG_REGISTRY_MISSING: {self.rag_path.name}"
            return
        try:
            sources = json.loads(self.rag_path.read_text(encoding="utf-8"))
            reg = VersionedEvidenceRegistry(sources)
            index: list[dict[str, Any]] = []
            for src in sources:
                passages_meta = []
                for p in src.get("passages", []):
                    txt = p.get("text", "")
                    preview = " ".join(txt.split())
                    if len(preview) > 58:
                        preview = preview[:57] + "…"
                    passages_meta.append({
                        "passage_id": p["passage_id"],
                        "start_offset": p["start_offset"],
                        "end_offset": p["end_offset"],
                        "char_length": len(txt),
                        "verification_status": p.get("verification_status", "PROVISIONAL"),
                        "semantic_status": p.get("semantic_status", "KNOWN"),
                        "preview": preview,
                    })
                index.append({
                    "source_id": src["source_id"],
                    "title": src["title"],
                    "authority": src["authority"],
                    "url": src["url"],
                    "version": src["version"],
                    "jurisdiction": src.get("jurisdiction"),
                    "published_at": src.get("published_at"),
                    "content_hash": reg.source_manifest(src["source_id"])["content_hash"],
                    "passage_count": len(passages_meta),
                    "passages": passages_meta,
                })
            self._rag_registry = reg
            self._rag_sources_index = index
            self._rag_error = None
        except (RegistryError, ValueError, OSError, KeyError) as exc:
            self._rag_registry = None
            self._rag_sources_index = []
            self._rag_error = f"RAG_REGISTRY_ERROR: {exc}"

    @property
    def rag_ready(self) -> bool:
        return self._rag_registry is not None

    def _try_load_geojson(self) -> None:
        if not self.geojson_path.is_file():
            self._geojson = None
            self._gis_error = f"GEOJSON_MISSING: {self.geojson_path.name}"
            return
        try:
            data = json.loads(self.geojson_path.read_text(encoding="utf-8"))
            if data.get("type") != "FeatureCollection" or not isinstance(data.get("features"), list):
                raise ValueError("INVALID_GEOJSON_TYPE")
            self._geojson = data
            self._gis_error = None
        except Exception as exc:
            self._geojson = None
            self._gis_error = f"GEOJSON_LOAD_ERROR: {type(exc).__name__}"

    @property
    def gis_ready(self) -> bool:
        return self._geojson is not None

    def _optional_modules(self) -> dict[str, dict[str, Any]]:
        mods = {k: dict(v) for k, v in OPTIONAL_MODULES_STATUS.items()}
        if self.gis_ready:
            mods["gis"] = {
                "enabled": True,
                "status": "COARSE_ADMIN_ONLY",
                "gate": "G5-Phase 1",
                "reason": "僅啟用行政區（29 區）粗尺度展示與選取（NLSC 7441，OGL v1）；無精確門牌座標，n < 20 灰底隱藏中位數。",
            }
        if self.rag_ready:
            total_p = sum(s["passage_count"] for s in self._rag_sources_index)
            mods["rag_evidence"] = {
                "enabled": True,
                "status": "READ_ONLY_PROVISIONAL",
                "gate": "G4 (CP05)",
                "reason": f"已接入 {len(self._rag_sources_index)} 份官方來源（共 {total_p} 段，唯讀 ID 檢索）；所有段落目前維持 PROVISIONAL，待 Owner 審核，不自動升級為 VERIFIED。",
            }
        return mods

    def _try_load(self) -> None:
        if not self.snapshot_path.is_file():
            self._loader = None
            self._load_error = f"SNAPSHOT_FILE_MISSING: {self.snapshot_path.name}"
            return
        try:
            self._loader = SnapshotLoader(self.snapshot_path)
            self._load_error = None
        except SnapshotError as exc:
            self._loader = None
            self._load_error = str(exc)
        except Exception as exc:
            self._loader = None
            self._load_error = f"SNAPSHOT_LOAD_ERROR: {type(exc).__name__}"

    @property
    def is_ready(self) -> bool:
        return self._loader is not None

    def health(self) -> dict[str, Any]:
        return {
            "status": "ok" if self.is_ready else "degraded",
            "snapshot_ready": self.is_ready,
            "snapshot_error": self._load_error,
            "mode": "DESCRIPTIVE_ONLY",
            "orchestration": "FIXED_WORKFLOW_ONLY",
            "gates": {k: v["status"] for k, v in self._optional_modules().items()},
            "gis_ready": self.gis_ready,
            "rag_ready": self.rag_ready,
            "rag_error": self._rag_error,
            "evidence_gate": "CP01_ENABLED",
            "checked_at_local": datetime.now(TZ_TW).isoformat(timespec="seconds"),
        }

    def metadata(self) -> dict[str, Any]:
        return {
            "mode": "DESCRIPTIVE_ONLY",
            "snapshot_ready": self.is_ready,
            "snapshot_error": self._load_error,
            "snapshot": {
                "snapshot_id": SNAPSHOT_ID,
                "catalog_url": CATALOG_URL,
                "source_url": SOURCE_URL,
                "expected_sha256": EXPECTED_SHA256,
                "expected_rows": EXPECTED_ROWS,
                "expected_columns": EXPECTED_COLUMNS,
                "rule_version": RULE_VERSION,
                "min_n": MIN_N,
                "max_clarification_rounds": MAX_CLARIFICATION_ROUNDS,
                "date_semantics_status": "UNKNOWN",
            },
            "allowed_districts": list(TAICHUNG_DISTRICTS),
            "default_release": PINNED_CP01_RELEASE,
            "releases": self.list_releases()["releases"],
            "allowed_building_types": list(BUILDING_TYPES.keys()),
            "allowed_parking": [
                {"value": "with", "label": "含車位 (+車位)"},
                {"value": "without", "label": "不含車位"},
            ],
            "view_modes": [
                {"value": "buyer", "label": "標的比較視角", "description": "聚焦符合預算之筆數、分母與價格區間對照（須由使用者主動選擇）"},
                {"value": "analyst", "label": "區域分布視角", "description": "額外展開 9 階段篩選排除漏斗與空白備註品質旗標"},
            ],
            "demo_preset": E09_DEMO_PRESET,
            "optional_modules": self._optional_modules(),
            "dify_embed": {
                "enabled": bool(os.environ.get("THIA_DIFY_CHATBOT_TOKEN", "").strip()),
                "token": os.environ.get("THIA_DIFY_CHATBOT_TOKEN", "").strip() or None,
                "base_url": os.environ.get("THIA_DIFY_BASE_URL", "https://udify.app").strip().rstrip("/"),
            },
            "limitations": DEFAULT_LIMITATIONS,
        }

    def compare(self, payload: dict[str, Any]) -> dict[str, Any]:
        trace_id = _make_trace_id()
        now_local = datetime.now(TZ_TW).isoformat(timespec="seconds")
        query_text = (payload.get("query_text") or "").strip()
        view_mode = payload.get("view_mode") or "buyer"
        release_key = (payload.get("release_key") or PINNED_CP01_RELEASE).strip()
        clarification_round = int(payload.get("clarification_round") or 0)

        # 1. Refusal guard (lines 03 / 29 of 30-line algorithm)
        refusal = check_unsupported_request(query_text)
        if refusal:
            return self._safe_failure(
                trace_id, now_local, "UNSUPPORTED_GUARANTEE_OR_ADVICE",
                refusal,
                suggestions=["請改為提供兩個臺中市行政區與明確住宅條件（房數、型態、面積、車位與預算），進行已揭露交易之描述性比較。"],
            )

        # 2. Merge explicit structured fields with conservative parsed fields (structured wins)
        parsed = parse_explicit_query(query_text)
        warnings: list[str] = list(parsed["warnings"])

        districts = payload.get("districts")
        if not districts:
            districts = parsed["districts"][:2]
            if len(parsed["districts"]) > 2:
                warnings.append(f"查詢文字提及 {len(parsed['districts'])} 個行政區，目前已先取前兩個：{districts[0]}、{districts[1]}。")
        districts = [d for d in (districts or []) if d]

        rooms = payload.get("rooms") if payload.get("rooms") is not None else parsed["rooms"]
        building_type = payload.get("building_type") or parsed["building_type"]
        parking = payload.get("parking") or parsed["parking"]
        area_min_m2 = payload.get("area_min_m2") if payload.get("area_min_m2") is not None else parsed["area_min_m2"]
        area_max_m2 = payload.get("area_max_m2") if payload.get("area_max_m2") is not None else parsed["area_max_m2"]
        budget_ntd = payload.get("budget_ntd") if payload.get("budget_ntd") is not None else parsed["budget_ntd"]

        # 3. Validate allowlists & required fields (never guess unstated preferences!)
        missing: list[str] = []
        questions: list[str] = []

        if len(districts) != 2:
            missing.append("districts")
            questions.append("請明確選擇「兩個」要比較的臺中市行政區（例如：北屯區與西屯區）。")
        elif districts[0] == districts[1]:
            missing.append("districts")
            questions.append("兩個比較行政區不能相同，請選擇兩個不同的臺中市行政區。")
        elif any(d not in TAICHUNG_DISTRICTS for d in districts):
            bad = [d for d in districts if d not in TAICHUNG_DISTRICTS]
            missing.append("districts")
            questions.append(f"目前僅支援臺中市 29 個行政區，無法辨識：{', '.join(bad)}。")

        if rooms is None:
            missing.append("rooms")
            questions.append("請問要篩選幾房（例如：3 房）？")
        if building_type is None:
            missing.append("building_type")
            questions.append("請問建物型態為何（住宅大樓／華廈／公寓／透天厝）？")
        elif building_type not in BUILDING_TYPES:
            missing.append("building_type")
            questions.append(f"不支援的建物型態「{building_type}」，請選：住宅大樓、華廈、公寓或透天厝。")
        if parking is None:
            missing.append("parking")
            questions.append("請問是否含車位（含車位／不含車位）？")
        elif parking not in {"with", "without"}:
            missing.append("parking")
            questions.append("車位條件僅接受「含車位」或「不含車位」。")
        if area_min_m2 is None or area_max_m2 is None:
            missing.append("area_range")
            questions.append("請問登記移轉面積區間（平方公尺，例如：90–150 m²）？")
        elif area_min_m2 <= 0 or area_max_m2 <= 0 or area_min_m2 > area_max_m2:
            missing.append("area_range")
            questions.append("面積區間需為正數且下限不得大於上限。")
        if budget_ntd is None:
            missing.append("budget_ntd")
            questions.append("請問預算上限為新臺幣多少元（例如：15,000,000）？")
        elif budget_ntd < 1:
            missing.append("budget_ntd")
            questions.append("預算上限必須大於 0 元。")

        if missing:
            next_round = clarification_round + 1
            if next_round > MAX_CLARIFICATION_ROUNDS:
                return self._safe_failure(
                    trace_id, now_local, "CLARIFICATION_BUDGET_EXCEEDED",
                    f"已超過最大補問輪數（{MAX_CLARIFICATION_ROUNDS} 輪），仍缺少必要篩選條件：{', '.join(missing)}。為避免自行推定偏好，系統已安全停止。",
                    suggestions=["請在左側表單一次填齊所有必要欄位，或點擊「載入 E09 示範條件」重新開始。"],
                )
            return {
                "status": "clarification_request",
                "trace_id": trace_id,
                "timestamp_local": now_local,
                "view_mode": view_mode,
                "clarification_round": next_round,
                "max_clarification_rounds": MAX_CLARIFICATION_ROUNDS,
                "missing_fields": missing,
                "questions": questions,
                "parsed_so_far": parsed,
                "warnings": warnings,
                "message": "為避免系統自行推定您的購屋偏好，請先補齊以下必要條件：",
                "optional_modules": self._optional_modules(),
            }

        # 4. Resolve release loader (fail closed if missing or SHA mismatch)
        active_loader, loader_err = self._resolve_loader(release_key)
        if active_loader is None:
            return self._safe_failure(
                trace_id, now_local, "CORE_DATA_UNAVAILABLE",
                f"核心交易快照（期別 {release_key}）無法載入或驗證失敗（{loader_err}）；不提供任何價格數字。",
                suggestions=["請確認伺服器已放置經 SHA-256 驗證之對應期別 CSV 至 data/raw/taichung/。"],
            )

        is_pinned_cp01 = release_key == PINNED_CP01_RELEASE
        if not is_pinned_cp01:
            warnings.append(
                f"目前檢視歷史期別「{DISPLAY_LABELS.get(release_key, release_key)}」：僅於該單一期別內比較（不跨年混算中位數）；CP01 Evidence Gate 白名單目前僅鎖定 115q3。"
            )
            if release_key == "115q1":
                warnings.append("註：115q1 原始檔含 1 筆異常未來日期（編號=1，民國年月 1151218，屬特殊關係交易），已由 SPECIAL_REMARK 規則排除。")

        # 5. Deterministic execution using P0-01/MultiRelease loader & P0-02 ComparisonService
        max_price_ntd = payload.get("max_price_ntd")
        cohort_ceiling = int(max_price_ntd) if max_price_ntd else max(int(budget_ntd), UNCAPPED_COHORT_CEILING_NTD)

        try:
            left_q = {
                "district": districts[0], "rooms": int(rooms), "building_type": building_type,
                "parking": parking, "area_min_m2": float(area_min_m2), "area_max_m2": float(area_max_m2),
                "max_price_ntd": cohort_ceiling, "request_id": trace_id,
            }
            right_q = {
                "district": districts[1], "rooms": int(rooms), "building_type": building_type,
                "parking": parking, "area_min_m2": float(area_min_m2), "area_max_m2": float(area_max_m2),
                "max_price_ntd": cohort_ceiling, "request_id": trace_id,
            }
            left_cohort = active_loader.query_transactions(left_q)
            right_cohort = active_loader.query_transactions(right_q)

            svc = ComparisonService(active_loader)  # type: ignore[arg-type]
            left_id = svc.register(left_cohort)
            right_id = svc.register(right_cohort)
            comp = svc.compare({
                "left_cohort_id": left_id,
                "right_cohort_id": right_id,
                "budget_ntd": int(budget_ntd),
                "request_id": trace_id,
            })
        except (QueryError, ComparisonError) as exc:
            return self._safe_failure(
                trace_id, now_local, f"TOOL_ERROR_{exc}",
                f"確定性比較工具拒絕此查詢（{exc}）；不提供價格數字。",
                suggestions=["請檢查篩選條件是否合理並重試。"],
            )

        # 5b. Validate numeric claims through CP01 EvidenceGate (115q3 only; do NOT fake for historical)
        trace = AuditTrace(trace_id)
        trace.append({"kind": "COMPARE_REQUEST", "request_id": trace_id, "release_key": release_key, "districts": districts, "view_mode": view_mode})
        prov_ref = left_cohort["provenance"]
        if is_pinned_cp01:
            source_registry = {
                prov_ref["snapshot_id"]: {
                    "source_url": prov_ref["source_url"],
                    "snapshot_id": prov_ref["snapshot_id"],
                    "sha256": prov_ref["sha256"],
                    "rule_version": prov_ref["rule_version"],
                    "now": prov_ref["loaded_at"],
                }
            }
            claims = self._build_numeric_claims(comp, trace_id)
            gate_result = EvidenceGate(source_registry, self._domain_gates).validate(comp, claims, trace_id, trace)
            audit_events = list(trace.events())
            if gate_result["status"] == "QUARANTINED":
                return self._safe_failure(
                    trace_id, now_local, "EVIDENCE_GATE_QUARANTINED",
                    f"Evidence Gate 已隔離此比較結果（{', '.join(gate_result['reason_codes'])}）；不提供價格數字。",
                    suggestions=["請檢查鎖定快照與規則版本是否一致，並聯絡系統管理員。"],
                    extra={"evidence_gate": gate_result, "audit_trace": audit_events},
                )
            gate_summary = {
                "status": gate_result["status"],
                "reason_codes": gate_result["reason_codes"],
                "response_hash": gate_result["response_hash"],
                "validated_claims_count": len(gate_result["claims"]),
                "domain_gates_review_status": self._domain_gates.get("review_status", "OPEN"),
            }
        else:
            resp_hash = trace.response_hash({"release_key": release_key, "tool_output_id": comp["tool_output_id"], "status": comp["comparison_status"]})
            trace.append({"kind": "GATE_SKIPPED_HISTORICAL", "release_key": release_key, "response_hash": resp_hash})
            audit_events = list(trace.events())
            gate_summary = {
                "status": "SKIPPED_NON_PINNED_RELEASE",
                "reason_codes": ["CP01_ALLOWLIST_IS_115Q3_ONLY"],
                "response_hash": resp_hash,
                "validated_claims_count": 0,
                "domain_gates_review_status": self._domain_gates.get("review_status", "OPEN"),
            }

        # 6. Enrich with deterministic P25/P75 (only when n >= MIN_N) & readable funnel
        left_out = self._enrich_side(active_loader, comp["left"], left_cohort)
        right_out = self._enrich_side(active_loader, comp["right"], right_cohort)

        if left_out["n"] == 0 and right_out["n"] == 0:
            return self._safe_failure(
                trace_id, now_local, "EMPTY_COHORT",
                "兩區在指定條件下皆為 0 筆樣本，無有效成交資料可比較。",
                suggestions=["請放寬面積區間、改選其他建物型態或行政區後再試。"],
                extra={"applied_filters": self._applied_filters(districts, rooms, building_type, parking, area_min_m2, area_max_m2, budget_ntd, cohort_ceiling)},
            )

        if comp["comparison_status"] == "INSUFFICIENT_SAMPLE":
            warnings.append(
                f"樣本數低於候選門檻（MIN_N = {MIN_N}）：低於門檻之行政區不顯示中位數、P25/P75 與預算佔比，避免小樣本誤導。"
            )

        return {
            "status": "cited_response",
            "trace_id": trace_id,
            "timestamp_local": now_local,
            "view_mode": view_mode,
            "evidence_status": "DESCRIPTIVE_ONLY",
            "release_key": release_key,
            "release_display": DISPLAY_LABELS.get(release_key, release_key),
            "evidence_gate": gate_summary,
            "audit_trace": audit_events,
            "comparison_status": comp["comparison_status"],
            "reason_codes": comp["reason_codes"],
            "tool_output_id": comp["tool_output_id"],
            "min_n_gate": MIN_N,
            "applied_filters": self._applied_filters(
                districts, rooms, building_type, parking, area_min_m2, area_max_m2, budget_ntd, cohort_ceiling
            ),
            "results": {
                "left": left_out,
                "right": right_out,
            },
            "provenance": {
                "catalog_title": f"臺中市不動產實價登錄資訊-110年後買賣案件（{DISPLAY_LABELS.get(release_key, release_key)}）",
                "catalog_url": CATALOG_URL,
                "source_url": prov_ref["source_url"],
                "snapshot_id": prov_ref["snapshot_id"],
                "sha256": prov_ref["sha256"],
                "rule_version": prov_ref["rule_version"],
                "license": "政府資料開放授權條款－第1版 (OGL v1)",
                "loaded_at_utc": prov_ref["loaded_at"],
            },
            "warnings": warnings,
            "limitations": DEFAULT_LIMITATIONS,
            "optional_modules": self._optional_modules(),
        }

    def _resolve_loader(self, release_key: str) -> tuple[Any | None, str | None]:
        if release_key == PINNED_CP01_RELEASE:
            return (self._loader, None) if self.is_ready else (None, self._load_error)
        try:
            return self._multi.get_loader(release_key), None
        except SnapshotError as exc:
            return None, str(exc)

    def list_releases(self) -> dict[str, Any]:
        items = self._multi.list_releases()
        if not items and self.is_ready:
            items = [{
                "release_key": PINNED_CP01_RELEASE,
                "display_label": DISPLAY_LABELS[PINNED_CP01_RELEASE],
                "rows": EXPECTED_ROWS,
                "sha256": EXPECTED_SHA256,
                "available": True,
                "loaded": True,
                "cp01_gate_pinned": True,
            }]
        return {
            "default_release": PINNED_CP01_RELEASE,
            "total_available": sum(1 for x in items if x.get("available")),
            "total_listed": len(items),
            "releases": items,
        }

    def _enrich_side(self, loader: Any, metric: dict[str, Any], cohort: dict[str, Any]) -> dict[str, Any]:
        rows = loader._cohort_rows[cohort["cohort_id"]]
        prices = [p for p in (_price(r["總價-元"]) for r in rows) if p is not None]
        n = metric["n"]
        p25 = _quantile(prices, 0.25) if n >= MIN_N else None
        p75 = _quantile(prices, 0.75) if n >= MIN_N else None

        # Build step-by-step funnel from input_population_n & exclusions
        running = cohort["input_population_n"]
        funnel = [{
            "code": "DISTRICT_POPULATION",
            "label": f"{cohort['district']} 全檔筆數",
            "excluded_n": 0,
            "remaining_n": running,
        }]
        for ex in cohort["exclusions"]:
            if ex["code"] == "PRICE_CEILING" and cohort["max_price_ntd"] >= UNCAPPED_COHORT_CEILING_NTD and ex["count"] == 0:
                continue
            running -= ex["count"]
            funnel.append({
                "code": ex["code"],
                "label": EXCLUSION_LABELS.get(ex["code"], ex["code"]),
                "excluded_n": ex["count"],
                "remaining_n": running,
            })

        return {
            "district": metric["district"],
            "cohort_id": metric["cohort_id"],
            "input_population_n": cohort["input_population_n"],
            "n": n,
            "at_or_below_budget_n": metric["at_or_below_budget_n"],
            "budget_share": round(metric["budget_share"], 4) if metric["budget_share"] is not None else None,
            "p25_total_ntd": p25,
            "median_total_ntd": metric["median_total_ntd"],
            "p75_total_ntd": p75,
            "unknown_blank_remark_n": cohort["unknown_n"],
            "meets_min_n": n >= MIN_N,
            "funnel": funnel,
        }

    @staticmethod
    def _applied_filters(
        districts: list[str], rooms: int, building_type: str, parking: str,
        area_min_m2: float, area_max_m2: float, budget_ntd: int, cohort_ceiling: int,
    ) -> dict[str, Any]:
        return {
            "districts": districts,
            "rooms": int(rooms),
            "building_type": building_type,
            "parking": parking,
            "area_min_m2": float(area_min_m2),
            "area_max_m2": float(area_max_m2),
            "budget_ntd": int(budget_ntd),
            "cohort_price_ceiling_ntd": None if cohort_ceiling >= UNCAPPED_COHORT_CEILING_NTD else cohort_ceiling,
            "date_filter_applied": False,
        }

    @staticmethod
    def _build_numeric_claims(comp: dict[str, Any], request_id: str) -> list[dict[str, Any]]:
        """Build exact NUMERIC claim dicts matching CP01 EvidenceGate._validate_claims."""
        claims: list[dict[str, Any]] = []
        for side in ("left", "right"):
            metric = comp[side]
            prov = metric["provenance"]
            for key in ("n", "at_or_below_budget_n"):
                claims.append({
                    "claim_type": "NUMERIC",
                    "request_id": request_id,
                    "side": side,
                    "metric": key,
                    "value": str(metric[key]),
                    "tool_output_id": comp["tool_output_id"],
                    "cohort_id": metric["cohort_id"],
                    "snapshot_id": prov["snapshot_id"],
                    "source_sha256": prov["sha256"],
                    "citation_url": prov["source_url"],
                })
            if metric["n"] >= MIN_N:
                for key in ("median_total_ntd", "budget_share"):
                    if metric.get(key) is not None:
                        claims.append({
                            "claim_type": "NUMERIC",
                            "request_id": request_id,
                            "side": side,
                            "metric": key,
                            "value": str(metric[key]),
                            "tool_output_id": comp["tool_output_id"],
                            "cohort_id": metric["cohort_id"],
                            "snapshot_id": prov["snapshot_id"],
                            "source_sha256": prov["sha256"],
                            "citation_url": prov["source_url"],
                        })
        return claims

    def rag_sources(self) -> dict[str, Any]:
        if not self.rag_ready:
            return {
                "enabled": False,
                "status": "NOT_CONNECTED",
                "error": self._rag_error,
                "message": "尚未載入 VersionedEvidenceRegistry；請先執行 build_rag_mvp_passages.py 或設定 THIA_RAG_REGISTRY_JSON。",
                "sources": [],
            }
        return {
            "enabled": True,
            "status": "READ_ONLY_PROVISIONAL",
            "gate": "G4 (CP05)",
            "note": "所有段落皆由 server-owned source_id／passage_id 唯讀檢索，目前維持 PROVISIONAL，待 Owner 審核。",
            "sources": self._rag_sources_index,
        }

    def rag_retrieve(self, source_id: str, passage_id: str, as_of: str | None = None) -> tuple[int, dict[str, Any]]:
        trace_id = _make_trace_id()
        if not self.rag_ready or self._rag_registry is None:
            return 503, {
                "status": "unavailable",
                "trace_id": trace_id,
                "error_code": "RAG_REGISTRY_UNAVAILABLE",
                "message": f"RAG 登錄檔未就緒（{self._rag_error}）。",
            }
        try:
            result = self._rag_registry.retrieve(source_id, passage_id, as_of=as_of)
            return 200, {
                "status": "ok",
                "trace_id": trace_id,
                "gate_promoted": False,
                "passage": result,
            }
        except RegistryError as exc:
            code = str(exc)
            http_code = 404 if code in {"UNKNOWN_SOURCE_ID", "UNKNOWN_PASSAGE_ID"} else 400
            return http_code, {
                "status": "rejected",
                "trace_id": trace_id,
                "error_code": code,
                "message": f"檢索遭 VersionedEvidenceRegistry 拒絕（{code}）。",
            }

    def rag_search(self, query: str, as_of: str | None = None, top_k: int = 3) -> tuple[int, dict[str, Any]]:
        """Keyword/bigram search over VersionedEvidenceRegistry passages with CP05 effective-date enforcement."""
        trace_id = _make_trace_id()
        q = (query or "").strip()
        if not q:
            return 400, {
                "status": "invalid_input",
                "trace_id": trace_id,
                "message": "請輸入查詢關鍵字或法規問題（例：房地合一稅短期持有、車位拆算、信用管制）。",
            }
        if not self.rag_ready or self._rag_registry is None:
            return 503, {
                "status": "unavailable",
                "trace_id": trace_id,
                "error_code": "RAG_REGISTRY_UNAVAILABLE",
                "message": f"RAG 登錄檔未就緒（{self._rag_error}）。",
            }

        import re

        # Tokenize ASCII words + CJK 2-char bigrams for dependency-free Chinese/English lexical matching
        q_low = q.lower()
        ascii_toks = [t for t in re.findall(r"[a-z0-9_]+", q_low) if len(t) >= 2]
        cjk_chunks = re.findall(r"[\u4e00-\u9fff]+", q)
        cjk_bigrams: list[str] = []
        for ch in cjk_chunks:
            if len(ch) == 1:
                cjk_bigrams.append(ch)
            else:
                for i in range(len(ch) - 1):
                    cjk_bigrams.append(ch[i : i + 2])
        tokens = list(dict.fromkeys(ascii_toks + cjk_bigrams))
        if not tokens:
            tokens = [q_low]

        scored: list[tuple[float, dict[str, Any]]] = []
        checked = 0
        for src in self._rag_sources_index:
            sid = src["source_id"]
            src_title = str(src.get("title") or "")
            for pmeta in src.get("passages", []):
                pid = pmeta["passage_id"]
                try:
                    p = self._rag_registry.retrieve(sid, pid, as_of=as_of)
                except RegistryError:
                    continue
                checked += 1
                text = str(p.get("text") or p.get("passage_text") or "")
                hay = f"{src_title} {text}".lower()
                hits = sum(1 for tok in tokens if tok in hay)
                if hits <= 0:
                    continue
                # Bonus for exact full-query or chunk match + title match
                bonus = 2.0 if q_low in hay else 0.0
                title_hits = sum(0.5 for tok in tokens if tok in src_title.lower())
                score = round((hits / len(tokens)) + bonus + title_hits, 4)
                scored.append((score, {
                    "source_id": sid,
                    "passage_id": pid,
                    "source_title": src_title,
                    "score": score,
                    "matched_tokens": hits,
                    "evidence_status": "PROVISIONAL",
                    "passage": p,
                }))

        scored.sort(key=lambda item: item[0], reverse=True)
        k = max(1, min(int(top_k or 3), 10))
        top_items = []
        for rank, (_, item) in enumerate(scored[:k], start=1):
            item["rank"] = rank
            top_items.append(item)

        return 200, {
            "status": "ok" if top_items else "no_match",
            "trace_id": trace_id,
            "query": q,
            "as_of": as_of,
            "gate_promoted": False,
            "total_valid_passages_checked": checked,
            "results": top_items,
            "note": "所有檢索段落皆通過 CP05 VersionedEvidenceRegistry 雜湊與有效日期檢查；目前維持 PROVISIONAL，僅供參考，不構成法律意見。",
        }

    def find_comparables(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Return Top-K strictly anonymized comparable historical transactions (NO raw street addresses)."""
        trace_id = _make_trace_id()
        release_key = (payload.get("release_key") or PINNED_CP01_RELEASE).strip()
        district = str(payload.get("district") or "").strip()
        building_type = str(payload.get("building_type") or "").strip()
        if district not in TAICHUNG_DISTRICTS or building_type not in BUILDING_TYPES:
            return 400, {
                "status": "invalid_input",
                "trace_id": trace_id,
                "message": "請提供有效的臺中市行政區與建物型態（住宅大樓、華廈、公寓、透天厝）。",
            }

        active_loader, loader_err = self._resolve_loader(release_key)
        if active_loader is None:
            return 503, {
                "status": "unavailable",
                "trace_id": trace_id,
                "reason_code": "CORE_DATA_UNAVAILABLE",
                "message": f"快照（{release_key}）未就緒（{loader_err}）。",
            }

        area_m2 = payload.get("area_m2")
        if area_m2 is None and payload.get("area_ping") is not None:
            area_m2 = float(payload["area_ping"]) * 3.305785
        target_area_m2 = float(area_m2) if area_m2 is not None else 115.0
        area_min = max(10.0, target_area_m2 * 0.70)
        area_max = min(1000.0, target_area_m2 * 1.30)

        rooms_raw = payload.get("rooms")
        parking_raw = payload.get("parking")
        target_price = payload.get("target_price_ntd")
        top_k = max(1, min(int(payload.get("top_k") or 5), 10))

        # Query matching rows using SnapshotLoader (or both parking modes if parking omitted)
        parking_modes = [parking_raw] if parking_raw in ("with", "without") else ["with", "without"]
        room_candidates = [int(rooms_raw)] if rooms_raw is not None else [1, 2, 3, 4, 5]
        matched_rows: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for pm in parking_modes:
            for rm in room_candidates:
                q = {
                    "district": district,
                    "rooms": rm,
                    "building_type": building_type,
                    "parking": pm,
                    "area_min_m2": area_min,
                    "area_max_m2": area_max,
                    "max_price_ntd": UNCAPPED_COHORT_CEILING_NTD,
                    "request_id": trace_id,
                }
                cohort = active_loader.query_transactions(q)
                for r in active_loader._cohort_rows[cohort["cohort_id"]]:
                    rid = str(r.get("編號") or "")
                    if rid and rid not in seen_ids:
                        seen_ids.add(rid)
                        matched_rows.append(r)

        prices = [p for p in (_price(r.get("總價-元", "")) for r in matched_rows) if p is not None]
        cohort_n = len(matched_rows)
        meets_min_n = cohort_n >= MIN_N

        scored_cases: list[tuple[float, dict[str, Any]]] = []
        for r in matched_rows:
            p = _price(r.get("總價-元", ""))
            try:
                a_m2 = float(r.get("建物移轉總面積-平方公尺") or 0.0)
            except ValueError:
                a_m2 = 0.0
            if p is None or a_m2 <= 0:
                continue
            area_diff = abs(a_m2 - target_area_m2) / max(target_area_m2, 1.0)
            price_diff = (abs(p - float(target_price)) / max(float(target_price), 1.0)) if target_price else 0.0
            dist_score = area_diff + 0.5 * price_diff
            sim_score = round(1.0 / (1.0 + dist_score), 4)
            p_type = (r.get("車位類別") or "").strip()
            has_pk = ("車位" in (r.get("交易標的") or "")) or bool(p_type)
            scored_cases.append((dist_score, {
                "case_ref": f"{release_key}:{r.get('編號', '')}",
                "release_key": release_key,
                "district": district,
                "building_type": building_type,
                "total_price_ntd": p,
                "area_m2": round(a_m2, 2),
                "area_ping": round(a_m2 / 3.305785, 1),
                "rooms": r.get("建物現況格局-房") or None,
                "halls": r.get("建物現況格局-廳") or None,
                "baths": r.get("建物現況格局-衛") or None,
                "age_years": r.get("屋齡") or None,
                "floor_summary": f"{r.get('移轉層次') or '—'} / {r.get('總層數') or '—'}",
                "has_parking": has_pk,
                "parking_type": p_type or "無",
                "has_management": r.get("有無管理組織") or "—",
                "remark_is_blank": not bool((r.get("備註") or "").strip()),
                "similarity_score": sim_score,
            }))

        scored_cases.sort(key=lambda x: x[0])
        comparables = [item for _, item in scored_cases[:top_k]]

        return 200, {
            "status": "ok" if comparables else "no_match",
            "trace_id": trace_id,
            "mode": "DESCRIPTIVE_ONLY",
            "release_key": release_key,
            "cohort_n": cohort_n,
            "meets_min_n": meets_min_n,
            "median_total_ntd": _quantile(prices, 0.5) if meets_min_n else None,
            "comparables": comparables,
            "privacy_note": "所有可比案例均已去識別化（不揭露個別門牌地址），僅供歷史成交參考。",
        }

    def gis_districts(self) -> dict[str, Any]:
        if not self.gis_ready or self._geojson is None:
            return {
                "enabled": False,
                "status": "DEFERRED",
                "error": self._gis_error,
                "message": "尚未載入臺中 29 區 GeoJSON；請先執行 G5-Phase 1 轉換腳本或設定 THIA_GEOJSON_PATH。",
            }
        return {
            "enabled": True,
            "status": "COARSE_ADMIN_ONLY",
            "gate": "G5-Phase 1",
            "min_n": MIN_N,
            "source": "內政部國土測繪中心 (NLSC) 7441 鄉鎮市區界線 (OGL v1)",
            "crs_note": "RFC 7946 [lon, lat]；僅供粗尺度行政區展示與選取，禁止用於距離計算。",
            "geojson": self._geojson,
            "district_context": (self._district_context or {}).get("districts"),
            "district_context_totals": (self._district_context or {}).get("totals"),
        }

    def trend(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Compute independent per-release medians for 1-2 districts (NEVER pools across releases)."""
        trace_id = _make_trace_id()
        districts = [d for d in (payload.get("districts") or []) if d in TAICHUNG_DISTRICTS][:2]
        rooms = payload.get("rooms")
        building_type = payload.get("building_type")
        parking = payload.get("parking")
        area_min_m2 = payload.get("area_min_m2")
        area_max_m2 = payload.get("area_max_m2")
        budget_ntd = payload.get("budget_ntd")
        if not districts or any(v is None for v in (rooms, building_type, parking, area_min_m2, area_max_m2, budget_ntd)):
            return {
                "status": "unavailable",
                "trace_id": trace_id,
                "reason_code": "INCOMPLETE_FILTERS",
                "message": "需提供行政區與完整篩選條件才能計算跨期趨勢。",
            }

        # Chronological order (oldest -> newest)
        avail = [r for r in reversed(self.list_releases()["releases"]) if r.get("available")]
        if not avail:
            return {
                "status": "unavailable",
                "trace_id": trace_id,
                "reason_code": "NO_RELEASES_AVAILABLE",
                "message": "目前沒有可用的本地期別快照。",
            }

        short_labels = {
            "110": "110年", "111": "111年", "112": "112年", "113": "113年", "114": "114年",
            "115q1": "115 Q1", "115q2": "115 Q2", "115q3": "115 Q3",
        }
        ceiling = max(int(budget_ntd), UNCAPPED_COHORT_CEILING_NTD)
        series: dict[str, list[dict[str, Any]]] = {d: [] for d in districts}
        release_keys: list[str] = []

        for rmeta in avail:
            rkey = rmeta["release_key"]
            loader, err = self._resolve_loader(rkey)
            if loader is None or err:
                continue
            release_keys.append(rkey)
            period_kind = "quarterly" if "q" in rkey else "annual"
            for dist in districts:
                q = {
                    "district": dist,
                    "rooms": int(rooms),
                    "building_type": building_type,
                    "parking": parking,
                    "area_min_m2": float(area_min_m2),
                    "area_max_m2": float(area_max_m2),
                    "max_price_ntd": ceiling,
                    "request_id": trace_id,
                }
                cohort = loader.query_transactions(q)
                n = cohort["n"]
                rows = loader._cohort_rows[cohort["cohort_id"]]
                prices = [p for p in (_price(r["總價-元"]) for r in rows) if p is not None]
                meets = n >= MIN_N
                series[dist].append({
                    "release_key": rkey,
                    "short_label": short_labels.get(rkey, rkey),
                    "period_kind": period_kind,
                    "n": n,
                    "meets_min_n": meets,
                    "median_total_ntd": _quantile(prices, 0.5) if meets else None,
                    "p25_total_ntd": _quantile(prices, 0.25) if meets else None,
                    "p75_total_ntd": _quantile(prices, 0.75) if meets else None,
                    "at_or_below_budget_n": sum(1 for p in prices if p <= int(budget_ntd)),
                    "cp01_gate_pinned": rkey == PINNED_CP01_RELEASE,
                })

        return {
            "status": "ok",
            "trace_id": trace_id,
            "mode": "DESCRIPTIVE_ONLY",
            "min_n": MIN_N,
            "budget_ntd": int(budget_ntd),
            "pooled_across_releases": False,
            "note": "各期分別獨立計算，不跨年混算中位數；期別為官方發布批次（非已驗證交易日期），110–114 為全年檔、115 Q1–Q3 為季檔，筆數不可直接跨單位比較。",
            "releases": release_keys,
            "districts": districts,
            "series": series,
        }

    def gis_summary(self, payload: dict[str, Any]) -> dict[str, Any]:
        trace_id = _make_trace_id()
        release_key = (payload.get("release_key") or PINNED_CP01_RELEASE).strip()
        active_loader, loader_err = self._resolve_loader(release_key)
        if active_loader is None:
            return {
                "status": "unavailable",
                "trace_id": trace_id,
                "reason_code": "CORE_DATA_UNAVAILABLE",
                "message": f"核心快照（{release_key}）未就緒（{loader_err}）。",
            }
        rooms = payload.get("rooms")
        building_type = payload.get("building_type")
        parking = payload.get("parking")
        area_min_m2 = payload.get("area_min_m2")
        area_max_m2 = payload.get("area_max_m2")
        budget_ntd = payload.get("budget_ntd")
        if any(v is None for v in (rooms, building_type, parking, area_min_m2, area_max_m2, budget_ntd)):
            return {
                "status": "unavailable",
                "trace_id": trace_id,
                "reason_code": "INCOMPLETE_FILTERS",
                "message": "需提供完整篩選條件才能計算全區著色統計。",
            }
        ceiling = max(int(budget_ntd), UNCAPPED_COHORT_CEILING_NTD)
        districts_out: dict[str, dict[str, Any]] = {}
        medians: list[int] = []
        for dist in TAICHUNG_DISTRICTS:
            q = {
                "district": dist,
                "rooms": int(rooms),
                "building_type": building_type,
                "parking": parking,
                "area_min_m2": float(area_min_m2),
                "area_max_m2": float(area_max_m2),
                "max_price_ntd": ceiling,
                "request_id": trace_id,
            }
            cohort = active_loader.query_transactions(q)
            n = cohort["n"]
            rows = active_loader._cohort_rows[cohort["cohort_id"]]
            prices = [p for p in (_price(r["總價-元"]) for r in rows) if p is not None]
            meets = n >= MIN_N
            med = _quantile(prices, 0.5) if meets else None
            if med is not None:
                medians.append(med)
            at_or_below = sum(1 for p in prices if p <= int(budget_ntd))
            districts_out[dist] = {
                "n": n,
                "meets_min_n": meets,
                "median_total_ntd": med,
                "at_or_below_budget_n": at_or_below,
                "unknown_blank_remark_n": cohort["unknown_n"],
            }
        return {
            "status": "ok",
            "trace_id": trace_id,
            "mode": "DESCRIPTIVE_ONLY",
            "min_n": MIN_N,
            "budget_ntd": int(budget_ntd),
            "median_min_ntd": min(medians) if medians else None,
            "median_max_ntd": max(medians) if medians else None,
            "qualified_district_count": len(medians),
            "districts": districts_out,
        }

    def _safe_failure(
        self,
        trace_id: str,
        timestamp_local: str,
        reason_code: str,
        message: str,
        *,
        suggestions: list[str] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "status": "safe_failure",
            "trace_id": trace_id,
            "timestamp_local": timestamp_local,
            "reason_code": reason_code,
            "message": message,
            "suggestions": suggestions or [],
            "limitations": DEFAULT_LIMITATIONS,
            "optional_modules": self._optional_modules(),
        }
        if extra:
            body.update(extra)
        return body
