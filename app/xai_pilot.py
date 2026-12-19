"""Live XAI Pilot v0.3 inference & TreeSHAP attribution service for the Web Dashboard.

Governance & Privacy:
- Status: PROVISIONAL_PILOT (PENDING Gate G1, G3, and G5 formal review; NOT official valuation).
- Does NOT use `民國年月` as feature or split key.
- Coarsens any optional road/address input to a 30-number interval / road-segment centroid
  (or district centroid fallback) and ALWAYS reports explicit positioning uncertainty (±m).
- Every estimate returns an explicit non-causal SHAP disclaimer and Mondrian 90% interval.
- Model bundle is saved under gitignored `models/ml-pilot-v03-xai-bundle.joblib`.
  Run `python -m app.xai_pilot --build` once locally to generate the live bundle.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import math
import re
import unicodedata
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import pandas as pd
from sklearn.neighbors import BallTree

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BUNDLE_PATH = REPO_ROOT / "models" / "ml-pilot-v03-xai-bundle.joblib"
DEFAULT_DATA_DIR = REPO_ROOT / "data" / "raw" / "taichung"
DEFAULT_GIS_DIR = REPO_ROOT / "data" / "processed" / "gis"
DEFAULT_MANIFEST_PATH = REPO_ROOT / "docs" / "research" / "evidence" / "stage1-taichung-110-115q3-manifest.json"

TZ_TW = timezone(timedelta(hours=8))
PING_TO_M2 = 3.305785
EARTH_RADIUS_KM = 6371.0088
MIN_ROAD_UNCERTAINTY_M = 150.0
ALLOWED_BUILDING_TYPES = ("住宅大樓", "華廈", "公寓", "透天厝")
EXCLUDED_REMARKS = ("預售屋", "特殊關係", "協議價購", "標讓售", "地清或未辦繼承")

NUMERIC_FEATURES: tuple[str, ...] = (
    "building_area_m2",
    "land_area_m2",
    "rooms",
    "halls",
    "baths",
    "age_years",
    "age_missing",
    "total_floors",
    "floors_missing",
    "transfer_floor",
    "has_parking",
    "has_management",
    "has_partition",
    "is_blank_remark",
    "area_to_land_ratio",
    "area_per_room",
    "floor_ratio",
    "is_high_rise",
    "is_top_floor",
    "parking_area_ratio",
    # v0.3 spatial accessibility & uncertainty features
    "dist_nearest_mrt_km",
    "dist_nearest_hospital_km",
    "dist_nearest_school_km",
    "mrt_within_1km",
    "hospitals_within_2km",
    "schools_within_1km",
    "loc_uncertainty_m",
    "loc_is_road_matched",
)
CATEGORICAL_FEATURES: tuple[str, ...] = (
    "district",
    "building_type",
    "parking_type",
    "urban_zoning",
)
ALL_FEATURES: tuple[str, ...] = NUMERIC_FEATURES + CATEGORICAL_FEATURES

FEATURE_LABELS_ZH: dict[str, str] = {
    "building_area_m2": "建物總面積（坪數）",
    "land_area_m2": "土地持分面積",
    "district": "所在行政區",
    "age_years": "屋齡",
    "age_missing": "屋齡資料完整度",
    "total_floors": "大樓總樓層",
    "floors_missing": "樓層資料完整度",
    "transfer_floor": "所在樓層",
    "floor_ratio": "樓層相對高度",
    "is_high_rise": "是否高樓層建築",
    "is_top_floor": "是否頂樓",
    "rooms": "房間數",
    "halls": "客廳數",
    "baths": "衛浴數",
    "has_parking": "有無車位",
    "parking_type": "車位類型",
    "parking_area_ratio": "車位面積占比",
    "has_management": "有無管委會",
    "has_partition": "有無隔間",
    "is_blank_remark": "備註欄狀態",
    "building_type": "建物型態",
    "urban_zoning": "土地使用分區",
    "area_to_land_ratio": "建坪／地坪比例",
    "area_per_room": "平均每空間面積",
    "dist_nearest_mrt_km": "最近捷運站距離",
    "dist_nearest_hospital_km": "最近醫院距離",
    "dist_nearest_school_km": "最近學校距離",
    "mrt_within_1km": "1km 內捷運站數",
    "hospitals_within_2km": "2km 內醫院數",
    "schools_within_1km": "1km 內學校數",
    "loc_uncertainty_m": "定位誤差範圍",
    "loc_is_road_matched": "道路區段定位命中",
}

NON_CAUSAL_DISCLAIMER = (
    "本結果為前導實驗模型試算（ML Pilot v0.3 / PROVISIONAL_PILOT，尚未通過正式核定）；"
    "距離係依 30 號區間／道路區段近似中心點估算（非精確單一門牌）；"
    "影響因素拆解（SHAP）僅反映模型計算歸因，不代表因果關係，亦不構成買賣或投資建議。"
)

DEFAULT_BENCHMARK_SUMMARY: dict[str, Any] = {
    "model_version": "ml-pilot-v0.3",
    "experiment_status": "PROVISIONAL_PILOT",
    "gate_status": "PENDING_G1_DATE_SEMANTICS_G3_OWNER_APPROVAL_G5_SPATIAL_REVIEW",
    "fold2_unified_mae_ntd": 2480000,
    "fold2_segmented_mae_ntd": 2458000,
    "fold2_r2": 0.8434,
    "fold2_mape_pct": 15.84,
    "spatial_5fold_mae_reduction_pct": -10.3,
    "ablation_mae_reduction_pct": -7.5,
    "mondrian_90_picp": 0.913,
    "mondrian_90_median_width_ntd": 7769000,
    "road_match_rate_pct": 90.5,
}

_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_ROAD_RE = re.compile(
    r"(?:臺中市|台中市)?(?:[^區鎮市鄉]+[區鎮市鄉])?"
    r"([^\d區鎮市鄉\s]+?(?:大道|路|街)(?:[一二三四五六七八九十]+段)?)"
)


def _safe_float(raw: str | None) -> float:
    s = (raw or "").strip()
    if not s:
        return float("nan")
    try:
        v = float(s)
        return v if math.isfinite(v) else float("nan")
    except ValueError:
        return float("nan")


def _parse_chinese_floor(raw: str | None) -> float:
    s = (raw or "").strip()
    if not s or s in ("全", "見其他登記事項", "夾層", "陽台", "屋頂突出物"):
        return float("nan")
    s = re.split(r"[，,、;；]", s)[0].strip()
    is_basement = "地下" in s
    s = s.replace("地下", "").replace("層", "").replace("樓", "").strip()
    if not s:
        return float("nan")
    if re.fullmatch(r"[0-9]+", s):
        val = float(int(s))
        return -val if is_basement else val
    total = 0
    if "十" in s:
        parts = s.split("十", 1)
        tens = _CN_DIGITS.get(parts[0], 1 if parts[0] == "" else -1)
        ones = _CN_DIGITS.get(parts[1], 0 if parts[1] == "" else -1)
        if tens < 0 or ones < 0:
            return float("nan")
        total = tens * 10 + ones
    elif len(s) == 1 and s in _CN_DIGITS:
        total = _CN_DIGITS[s]
    else:
        return float("nan")
    return -float(total) if is_basement else float(total)


def _normalize_btype(raw: str) -> str | None:
    s = (raw or "").strip()
    for p in ALLOWED_BUILDING_TYPES:
        if s.startswith(p):
            return p
    return None


def _extract_road_name(raw_text: str | None) -> str | None:
    """Normalize and extract road/street segment only (never retains exact house numbers)."""
    norm = unicodedata.normalize("NFKC", raw_text or "").replace("台", "臺").strip()
    if not norm:
        return None
    m = _ROAD_RE.search(norm)
    if m:
        return m.group(1).strip()
    # If user directly typed a short road name like "文心南路"
    cleaned = re.sub(r"\d+.*$", "", norm).strip()
    return cleaned if cleaned else None


def _load_district_centroids(geojson_path: Path) -> dict[str, dict[str, float]]:
    gj = json.loads(geojson_path.read_text(encoding="utf-8"))
    out: dict[str, dict[str, float]] = {}
    for feat in gj.get("features", []):
        props = feat.get("properties", {})
        name = str(props.get("district") or props.get("TOWNNAME") or "").strip()
        geom = feat.get("geometry", {})
        pts: list[tuple[float, float]] = []
        if geom.get("type") == "Polygon":
            for ring in geom.get("coordinates", []):
                pts.extend((float(y), float(x)) for x, y in ring)
        elif geom.get("type") == "MultiPolygon":
            for poly in geom.get("coordinates", []):
                for ring in poly:
                    pts.extend((float(y), float(x)) for x, y in ring)
        if name and pts:
            lats = [p[0] for p in pts]
            lons = [p[1] for p in pts]
            dlat_m = (max(lats) - min(lats)) * 111_000.0 / 2.0
            dlon_m = (max(lons) - min(lons)) * 101_000.0 / 2.0
            out[name] = {
                "lat": sum(lats) / len(lats),
                "lon": sum(lons) / len(lons),
                "equiv_radius_m": round(max(1500.0, math.hypot(dlat_m, dlon_m) * 0.65), 0),
            }
    return out


def _load_road_lookup(roads_path: Path) -> dict[str, dict[str, float]]:
    raw = json.loads(roads_path.read_text(encoding="utf-8"))
    out: dict[str, dict[str, float]] = {}
    for name, info in raw.get("roads", {}).items():
        key = unicodedata.normalize("NFKC", name).replace("台", "臺").strip()
        if key:
            out[key] = {
                "lat": float(info["lat"]),
                "lon": float(info["lon"]),
                "half_span_m": float(info.get("half_span_m", 300.0)),
            }
    return out


def _compute_poi_arrays(
    lats: np.ndarray,
    lons: np.ndarray,
    pois: dict[str, list[dict[str, Any]]],
) -> dict[str, np.ndarray]:
    q_rad = np.radians(np.column_stack([lats, lons]))

    def _q(items: list[dict[str, Any]], r_km: float) -> tuple[np.ndarray, np.ndarray]:
        pts = np.radians(np.array([[float(it["lat"]), float(it["lon"])] for it in items], dtype=float))
        tree = BallTree(pts, metric="haversine")
        d_rad, _ = tree.query(q_rad, k=1)
        cnt = tree.query_radius(q_rad, r=r_km / EARTH_RADIUS_KM, count_only=True)
        return d_rad[:, 0] * EARTH_RADIUS_KM, cnt.astype(float)

    mrt_d, mrt_c = _q(pois["mrt"], 1.0)
    hosp_d, hosp_c = _q(pois["hospitals"], 2.0)
    sch_d, sch_c = _q(pois["schools"], 1.0)
    return {
        "dist_nearest_mrt_km": mrt_d,
        "dist_nearest_hospital_km": hosp_d,
        "dist_nearest_school_km": sch_d,
        "mrt_within_1km": mrt_c,
        "hospitals_within_2km": hosp_c,
        "schools_within_1km": sch_c,
    }


def build_xai_bundle(
    bundle_path: Path = DEFAULT_BUNDLE_PATH,
    manifest_path: Path = DEFAULT_MANIFEST_PATH,
    data_dir: Path = DEFAULT_DATA_DIR,
    gis_dir: Path = DEFAULT_GIS_DIR,
    seed: int = 42,
) -> Path:
    """Train ML Pilot v0.3 Unified XGBoost + Mondrian Conformal quantiles + spatial lookups and save bundle."""
    from sklearn.compose import ColumnTransformer
    from sklearn.impute import SimpleImputer
    from sklearn.pipeline import Pipeline
    from sklearn.preprocessing import OneHotEncoder, StandardScaler
    from xgboost import XGBRegressor

    dist_centroids = _load_district_centroids(gis_dir / "taichung-29-districts.geojson")
    road_lookup = _load_road_lookup(gis_dir / "taichung-roads-osm.json")
    pois_raw = json.loads((gis_dir / "taichung-pois-osm.json").read_text(encoding="utf-8"))
    pois = {k: pois_raw[k] for k in ("mrt", "hospitals", "schools")}
    default_center = {"lat": 24.1477, "lon": 120.6736, "equiv_radius_m": 3000.0}

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    rows: list[dict[str, Any]] = []
    lats_list: list[float] = []
    lons_list: list[float] = []

    for res in manifest["resources"]:
        rkey = res["release_key"]
        if rkey not in ("110", "111", "112", "113", "114"):
            continue
        csv_path = data_dir / res["local_file"]
        if not csv_path.is_file():
            raise FileNotFoundError(f"MISSING_RELEASE_CSV: {csv_path}")
        raw_bytes = csv_path.read_bytes()
        with io.TextIOWrapper(io.BytesIO(raw_bytes), encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle):
                c = {(k or "").lstrip("\ufeff").strip(): (v or "").strip() for k, v in row.items()}
                if not c.get("交易標的", "").startswith("房地(土地+建物)"):
                    continue
                btype = _normalize_btype(c.get("建物型態", ""))
                if btype is None or c.get("主要用途", "") != "住家用":
                    continue
                remark = c.get("備註", "")
                if any(kw in remark for kw in EXCLUDED_REMARKS):
                    continue
                price = _safe_float(c.get("總價-元"))
                b_area = _safe_float(c.get("建物移轉總面積-平方公尺"))
                if math.isnan(price) or math.isnan(b_area) or not (1_000_000 <= price <= 100_000_000) or not (10.0 <= b_area <= 1000.0):
                    continue

                l_area = _safe_float(c.get("土地移轉總面積-平方公尺"))
                rooms = _safe_float(c.get("建物現況格局-房"))
                halls = _safe_float(c.get("建物現況格局-廳"))
                baths = _safe_float(c.get("建物現況格局-衛"))
                age = _safe_float(c.get("屋齡"))
                if not math.isnan(age) and (age < 0 or age > 120):
                    age = float("nan")
                t_floors = _parse_chinese_floor(c.get("總層數"))
                if not math.isnan(t_floors) and (t_floors <= 0 or t_floors > 100):
                    t_floors = float("nan")
                tr_floor = _parse_chinese_floor(c.get("移轉層次"))

                p_type = c.get("車位類別", "") or "NONE"
                p_area = _safe_float(c.get("車位移轉總面積-平方公尺"))
                p_price = _safe_float(c.get("車位總價-元"))
                p_area_val = 0.0 if math.isnan(p_area) else max(p_area, 0.0)
                p_price_val = 0.0 if math.isnan(p_price) else max(p_price, 0.0)
                has_parking = 1 if ("車位" in c.get("交易標的", "") or p_type != "NONE" or p_area_val > 0 or p_price_val > 0) else 0

                l_safe = l_area if (not math.isnan(l_area) and l_area > 0) else float("nan")
                area_to_land = min(b_area / max(l_safe, 1.0), 50.0) if not math.isnan(l_safe) else float("nan")
                r_sum = sum(x for x in (rooms, halls, baths) if not math.isnan(x))
                area_per_room = (b_area / r_sum) if r_sum > 0 else float("nan")
                floor_ratio = (tr_floor / t_floors) if (not math.isnan(tr_floor) and not math.isnan(t_floors) and t_floors > 0) else float("nan")
                if not math.isnan(floor_ratio):
                    floor_ratio = max(-0.5, min(floor_ratio, 1.2))

                district = c.get("鄉鎮市區", "") or "MISSING"
                rd_name = _extract_road_name(c.get("土地區段位置-建物區段門牌", ""))
                rd_info = road_lookup.get(rd_name) if rd_name else None
                if rd_info is not None:
                    lat, lon = rd_info["lat"], rd_info["lon"]
                    unc_m = max(MIN_ROAD_UNCERTAINTY_M, rd_info["half_span_m"])
                    is_matched = 1
                else:
                    dc = dist_centroids.get(district, default_center)
                    lat, lon = dc["lat"], dc["lon"]
                    unc_m = dc["equiv_radius_m"]
                    is_matched = 0

                lats_list.append(lat)
                lons_list.append(lon)
                rows.append({
                    "release_key": rkey,
                    "target_ntd": price,
                    "building_area_m2": b_area,
                    "land_area_m2": l_area,
                    "rooms": rooms,
                    "halls": halls,
                    "baths": baths,
                    "age_years": age,
                    "age_missing": 1 if math.isnan(age) else 0,
                    "total_floors": t_floors,
                    "floors_missing": 1 if math.isnan(t_floors) else 0,
                    "transfer_floor": tr_floor,
                    "has_parking": has_parking,
                    "has_management": 1 if c.get("有無管理組織") == "有" else 0,
                    "has_partition": 1 if c.get("建物現況格局-隔間") == "有" else 0,
                    "is_blank_remark": 1 if not remark else 0,
                    "area_to_land_ratio": area_to_land,
                    "area_per_room": area_per_room,
                    "floor_ratio": floor_ratio,
                    "is_high_rise": 1 if (not math.isnan(t_floors) and t_floors >= 10) else 0,
                    "is_top_floor": 1 if (not math.isnan(tr_floor) and not math.isnan(t_floors) and t_floors >= 3 and abs(tr_floor - t_floors) < 1e-6) else 0,
                    "parking_area_ratio": min(p_area_val / max(b_area, 1.0), 0.8),
                    "loc_uncertainty_m": unc_m,
                    "loc_is_road_matched": is_matched,
                    "district": district,
                    "building_type": btype,
                    "parking_type": p_type,
                    "urban_zoning": c.get("都市土地使用分區", "") or "NON_URBAN_OR_BLANK",
                })

    df = pd.DataFrame(rows)
    poi_arrs = _compute_poi_arrays(np.array(lats_list, dtype=float), np.array(lons_list, dtype=float), pois)
    for k, arr in poi_arrs.items():
        df[k] = arr

    tr_df = df[df["release_key"].isin(("110", "111", "112", "113"))].reset_index(drop=True)
    cal_df = df[df["release_key"] == "114"].reset_index(drop=True)

    num_pipe = Pipeline([("imputer", SimpleImputer(strategy="median")), ("scaler", StandardScaler())])
    cat_pipe = Pipeline([
        ("imputer", SimpleImputer(strategy="constant", fill_value="MISSING")),
        ("ohe", OneHotEncoder(handle_unknown="ignore", sparse_output=False, min_frequency=20)),
    ])
    pre = ColumnTransformer([("num", num_pipe, list(NUMERIC_FEATURES)), ("cat", cat_pipe, list(CATEGORICAL_FEATURES))])
    model = XGBRegressor(
        n_estimators=300, max_depth=6, learning_rate=0.06,
        subsample=0.8, colsample_bytree=0.8, reg_lambda=1.0,
        random_state=seed, n_jobs=-1, verbosity=0,
    )
    pipe = Pipeline([("pre", pre), ("model", model)])
    pipe.fit(tr_df[list(ALL_FEATURES)], np.log1p(tr_df["target_ntd"].to_numpy(dtype=float)))

    # Mondrian Conformal 90% quantiles on release 114
    pred_cal = np.expm1(pipe.predict(cal_df[list(ALL_FEATURES)]))
    y_cal = cal_df["target_ntd"].to_numpy(dtype=float)
    scores = np.abs(np.log1p(np.maximum(y_cal, 1.0)) - np.log1p(np.maximum(pred_cal, 1.0)))
    alpha = 0.10
    global_q = float(np.quantile(scores, min(1.0, math.ceil((len(scores) + 1) * (1.0 - alpha)) / len(scores)), method="higher"))
    mondrian_q: dict[str, float] = {"__global__": round(global_q, 4)}
    for btype in ALLOWED_BUILDING_TYPES:
        mask = (cal_df["building_type"] == btype).to_numpy()
        if int(mask.sum()) >= 30:
            lvl = min(1.0, math.ceil((int(mask.sum()) + 1) * (1.0 - alpha)) / int(mask.sum()))
            mondrian_q[btype] = round(float(np.quantile(scores[mask], lvl, method="higher")), 4)
        else:
            mondrian_q[btype] = round(global_q, 4)

    land_ratio_medians: dict[str, float] = {}
    for btype in ALLOWED_BUILDING_TYPES:
        sub = tr_df[(tr_df["building_type"] == btype) & (tr_df["land_area_m2"] > 0)]
        land_ratio_medians[btype] = float(np.median(sub["land_area_m2"] / sub["building_area_m2"])) if len(sub) else 0.25

    rng = np.random.default_rng(seed)
    bg_idx = rng.choice(len(tr_df), size=min(100, len(tr_df)), replace=False)
    X_bg = pipe.named_steps["pre"].transform(tr_df.iloc[bg_idx][list(ALL_FEATURES)])

    bundle = {
        "schema_version": "ml-pilot-v0.3-xai-bundle",
        "built_at": datetime.now(TZ_TW).isoformat(timespec="seconds"),
        "train_n": int(len(tr_df)),
        "cal_n": int(len(cal_df)),
        "pipeline": pipe,
        "mondrian_q": mondrian_q,
        "land_ratio_medians": land_ratio_medians,
        "dist_centroids": dist_centroids,
        "road_lookup": road_lookup,
        "pois": pois,
        "shap_bg": X_bg,
        "feature_names_out": list(pipe.named_steps["pre"].get_feature_names_out()),
        "benchmark": DEFAULT_BENCHMARK_SUMMARY,
    }
    bundle_path.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(bundle, bundle_path, compress=3)
    return bundle_path


class XaiPilotService:
    """Lazy-loaded XAI Pilot v0.3 inference service with spatial distance & uncertainty reporting."""

    def __init__(self, bundle_path: str | Path | None = None) -> None:
        self.bundle_path = Path(bundle_path) if bundle_path else DEFAULT_BUNDLE_PATH
        self._bundle: dict[str, Any] | None = None
        self._explainer: Any = None
        self._poi_trees: dict[str, tuple[BallTree, list[dict[str, Any]]]] = {}
        self._load_error: str | None = None

    def _ensure_loaded(self) -> bool:
        if self._bundle is not None:
            return True
        if not self.bundle_path.is_file():
            self._load_error = "MODEL_ARTIFACT_NOT_BUILT"
            return False
        try:
            import shap

            self._bundle = joblib.load(self.bundle_path)
            xgb_model = self._bundle["pipeline"].named_steps["model"]
            self._explainer = shap.TreeExplainer(
                xgb_model,
                data=self._bundle["shap_bg"],
                feature_perturbation="interventional",
            )
            self._poi_trees = {}
            for k in ("mrt", "hospitals", "schools"):
                items = self._bundle["pois"][k]
                pts = np.radians(np.array([[float(it["lat"]), float(it["lon"])] for it in items], dtype=float))
                self._poi_trees[k] = (BallTree(pts, metric="haversine"), items)
            self._load_error = None
            return True
        except Exception as exc:  # pragma: no cover
            self._load_error = f"MODEL_LOAD_FAILED: {exc}"
            return False

    def _resolve_location_and_pois(self, district: str, road_segment: str | None) -> dict[str, Any]:
        assert self._bundle is not None
        rd_name = _extract_road_name(road_segment)
        rd_info = self._bundle["road_lookup"].get(rd_name) if rd_name else None
        if rd_info is not None:
            lat, lon = rd_info["lat"], rd_info["lon"]
            unc_m = max(MIN_ROAD_UNCERTAINTY_M, rd_info["half_span_m"])
            tier = "ROAD_SEGMENT_30NUM_APPROX"
            tier_label = f"道路區段「{rd_name}」30 號區間近似"
            is_matched = 1
        else:
            dc = self._bundle["dist_centroids"].get(district, {"lat": 24.1477, "lon": 120.6736, "equiv_radius_m": 3000.0})
            lat, lon = dc["lat"], dc["lon"]
            unc_m = dc["equiv_radius_m"]
            tier = "DISTRICT_CENTROID_FALLBACK"
            tier_label = f"{district}行政區中心點近似（輸入路段可縮小誤差）"
            is_matched = 0

        q_rad = np.radians(np.array([[lat, lon]], dtype=float))

        def _nearest(key: str, r_km: float) -> tuple[float, int, str]:
            tree, items = self._poi_trees[key]
            d_rad, idx = tree.query(q_rad, k=1)
            cnt = int(tree.query_radius(q_rad, r=r_km / EARTH_RADIUS_KM, count_only=True)[0])
            return float(d_rad[0, 0] * EARTH_RADIUS_KM), cnt, str(items[int(idx[0, 0])]["name"])

        mrt_d, mrt_c, mrt_name = _nearest("mrt", 1.0)
        hosp_d, hosp_c, hosp_name = _nearest("hospitals", 2.0)
        sch_d, sch_c, sch_name = _nearest("schools", 1.0)

        return {
            "tier": tier,
            "tier_label": tier_label,
            "loc_uncertainty_m": round(unc_m, 0),
            "loc_is_road_matched": is_matched,
            "matched_road": rd_name if is_matched else None,
            "center_lat": round(lat, 6),
            "center_lon": round(lon, 6),
            "dist_nearest_mrt_km": round(mrt_d, 2),
            "nearest_mrt_name": mrt_name,
            "mrt_within_1km": mrt_c,
            "dist_nearest_hospital_km": round(hosp_d, 2),
            "nearest_hospital_name": hosp_name,
            "hospitals_within_2km": hosp_c,
            "dist_nearest_school_km": round(sch_d, 2),
            "nearest_school_name": sch_name,
            "schools_within_1km": sch_c,
        }

    def nearby_amenities(
        self,
        district: str,
        road_segment: str | None = None,
        top_k: int = 5,
    ) -> tuple[int, dict[str, Any]]:
        """List Top-K nearest MRT stations, hospitals, and schools around a 30-num/road or district center."""
        if not self._ensure_loaded() or self._bundle is None:
            return 503, {
                "status": "unavailable",
                "code": "MODEL_ARTIFACT_NOT_BUILT",
                "message": "本機尚未載入 v0.3 空間索引，請先執行 `python -m app.xai_pilot --build`。",
            }
        dist = (district or "").strip()
        if not dist:
            return 400, {"status": "invalid_input", "message": "請提供臺中市行政區名稱（例：北屯區、西屯區）。"}

        sp = self._resolve_location_and_pois(dist, road_segment)
        lat, lon = float(sp["center_lat"]), float(sp["center_lon"])
        q_rad = np.radians(np.array([[lat, lon]], dtype=float))
        k = max(1, min(int(top_k or 5), 10))

        def _top_k(key: str) -> list[dict[str, Any]]:
            tree, items = self._poi_trees[key]
            kk = min(k, len(items))
            d_rad, idxs = tree.query(q_rad, k=kk)
            out = []
            for d, idx in zip(d_rad[0], idxs[0]):
                it = items[int(idx)]
                out.append({
                    "name": str(it["name"]),
                    "distance_km": round(float(d * EARTH_RADIUS_KM), 2),
                    "lat": float(it["lat"]),
                    "lon": float(it["lon"]),
                })
            return out

        return 200, {
            "status": "ok",
            "district": dist,
            "road_segment_matched": sp["matched_road"],
            "positioning": {
                "tier": sp["tier"],
                "tier_label": sp["tier_label"],
                "loc_uncertainty_m": sp["loc_uncertainty_m"],
                "center_lat": lat,
                "center_lon": lon,
            },
            "transit_mrt": _top_k("mrt"),
            "hospitals": _top_k("hospitals"),
            "schools": _top_k("schools"),
            "poi_source": "OpenStreetMap Overpass API (ODbL) — 臺中 18 座捷運綠線站、61 家醫院、449 所學校",
            "uncertainty_note": f"距離依{sp['tier_label']}估算，定位誤差半徑約 ±{int(sp['loc_uncertainty_m'])} 公尺（非精確單一門牌）。",
        }

    def render_nearby_map_svg(
        self,
        district: str,
        road_segment: str | None = None,
        top_k: int = 5,
    ) -> tuple[int, str]:
        """Render a high-detail SVG map with real Web Mercator street basemap tiles, uncertainty circle,
        scale bar, north arrow, numbered pins, and a zero-overlap right-hand POI legend."""
        import base64
        import urllib.request
        from html import escape

        code, data = self.nearby_amenities(district, road_segment, top_k=top_k)
        if code != 200:
            return code, f"<svg xmlns='http://www.w3.org/2000/svg' width='600' height='120'><text x='20' y='60'>{escape(data.get('message', 'Error'))}</text></svg>"

        pos = data["positioning"]
        clat, clon = float(pos["center_lat"]), float(pos["center_lon"])
        unc_m = float(pos["loc_uncertainty_m"])

        all_pts: list[tuple[float, float]] = [(clat, clon)]
        for grp in ("transit_mrt", "hospitals", "schools"):
            for it in data[grp]:
                all_pts.append((float(it["lat"]), float(it["lon"])))

        # Layout: 960x560 (left 690px real street map + right 235px numbered POI sidebar)
        W, H = 960, 560
        ML, MT, MAP_W, MAP_H = 18, 56, 684, 480
        SIDE_X = ML + MAP_W + 14

        def latlon_to_world_px(la: float, lo: float, z: int) -> tuple[float, float]:
            n = 256.0 * (2 ** z)
            x = (lo + 180.0) / 360.0 * n
            sin_lat = math.sin(math.radians(la))
            y = (0.5 - math.log((1.0 + sin_lat) / (1.0 - sin_lat)) / (4.0 * math.pi)) * n
            return x, y

        # Pick best Web Mercator zoom z in [11..15] so all POIs + uncertainty circle fit with margin
        lats = [p[0] for p in all_pts]
        lons = [p[1] for p in all_pts]
        unc_deg_lat = unc_m / 111_000.0
        unc_deg_lon = unc_m / (111_000.0 * max(math.cos(math.radians(clat)), 0.5))
        min_la = min(min(lats), clat - unc_deg_lat)
        max_la = max(max(lats), clat + unc_deg_lat)
        min_lo = min(min(lons), clon - unc_deg_lon)
        max_lo = max(max(lons), clon + unc_deg_lon)

        best_z = 13
        for z in range(15, 10, -1):
            x0, y0 = latlon_to_world_px(max_la, min_lo, z)
            x1, y1 = latlon_to_world_px(min_la, max_lo, z)
            if (x1 - x0) <= MAP_W * 0.78 and (y1 - y0) <= MAP_H * 0.78:
                best_z = z
                break

        mid_la = (min_la + max_la) / 2.0
        mid_lo = (min_lo + max_lo) / 2.0
        mid_wx, mid_wy = latlon_to_world_px(mid_la, mid_lo, best_z)
        origin_wx = mid_wx - MAP_W / 2.0
        origin_wy = mid_wy - MAP_H / 2.0

        def proj(la: float, lo: float) -> tuple[float, float]:
            wx, wy = latlon_to_world_px(la, lo, best_z)
            return round(ML + (wx - origin_wx), 1), round(MT + (wy - origin_wy), 1)

        # Fetch & cache official free Taiwan NLSC EMAP WMTS tiles (fallback to OSM Standard; zero API key!)
        if not hasattr(self, "_tile_cache"):
            self._tile_cache: dict[tuple[int, int, int], tuple[str, str]] = {}
        tx_min = int(math.floor(origin_wx / 256.0))
        tx_max = int(math.floor((origin_wx + MAP_W) / 256.0))
        ty_min = int(math.floor(origin_wy / 256.0))
        ty_max = int(math.floor((origin_wy + MAP_H) / 256.0))

        tile_elems: list[str] = []
        max_tile = (2 ** best_z) - 1
        for tx in range(max(0, tx_min), min(max_tile, tx_max) + 1):
            for ty in range(max(0, ty_min), min(max_tile, ty_max) + 1):
                key = (best_z, tx, ty)
                cached = self._tile_cache.get(key)
                if cached is None:
                    candidates = (
                        (f"https://wmts.nlsc.gov.tw/wmts/EMAP/default/GoogleMapsCompatible/{best_z}/{ty}/{tx}", "image/jpeg"),
                        (f"https://tile.openstreetmap.org/{best_z}/{tx}/{ty}.png", "image/png"),
                    )
                    cached = ("", "")
                    for url, default_mime in candidates:
                        try:
                            req = urllib.request.Request(url, headers={"User-Agent": "Taiwan-Housing-Intelligence-Agent/0.3"})
                            with urllib.request.urlopen(req, timeout=4.0) as resp:
                                raw = resp.read()
                                if len(raw) > 500:
                                    mime = (resp.headers.get("Content-Type") or default_mime).split(";")[0].strip()
                                    cached = (mime, base64.b64encode(raw).decode("ascii"))
                                    break
                        except Exception:
                            continue
                    if len(self._tile_cache) < 256:
                        self._tile_cache[key] = cached
                mime, b64 = cached
                if b64:
                    ix = round(ML + tx * 256.0 - origin_wx, 1)
                    iy = round(MT + ty * 256.0 - origin_wy, 1)
                    tile_elems.append(
                        f'<image x="{ix}" y="{iy}" width="256" height="256" href="data:{mime};base64,{b64}"/>'
                    )

        cx, cy = proj(clat, clon)
        # Exact Web Mercator meters-per-pixel at clat
        m_per_px = 156543.03392 * math.cos(math.radians(clat)) / (2 ** best_z)
        r_px = max(10.0, min(210.0, unc_m / max(m_per_px, 0.1)))

        # Scale bar calculation (pick nice round distance: 200m, 500m, 1km, 2km, 5km)
        scale_m = 500
        for cand in (200, 500, 1000, 2000, 5000):
            if 55 <= cand / m_per_px <= 145:
                scale_m = cand
                break
        scale_px = round(scale_m / m_per_px, 1)
        scale_txt = f"{scale_m // 1000} km" if scale_m >= 1000 else f"{scale_m} m"

        title_loc = f"{district}・{pos['tier_label']}"
        sub = f"定位誤差範圍約 ±{int(unc_m):,} 公尺（30 號區間／路段近似，非單一門牌）｜底圖：內政部國土測繪中心 NLSC 臺灣通用電子地圖"

        svg: list[str] = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" style="font-family:Noto Sans TC,Microsoft JhengHei,sans-serif;background:#ffffff">',
            "<defs>",
            f'<clipPath id="map-clip"><rect x="{ML}" y="{MT}" width="{MAP_W}" height="{MAP_H}" rx="8"/></clipPath>',
            '<filter id="pin-shadow" x="-30%" y="-30%" width="160%" height="160%"><feDropShadow dx="0" dy="1.5" stdDeviation="1.6" flood-color="#0f172a" flood-opacity="0.32"/></filter>',
            "</defs>",
            f'<rect x="0" y="0" width="{W}" height="{H}" fill="#ffffff" rx="10"/>',
            f'<text x="{ML}" y="26" font-size="16" font-weight="700" fill="#0c4a5a">{escape(title_loc)} — 周邊交通／醫療／教育詳圖</text>',
            f'<text x="{ML}" y="44" font-size="11" fill="#64748b">{escape(sub)}</text>',
            f'<g clip-path="url(#map-clip)">',
            f'<rect x="{ML}" y="{MT}" width="{MAP_W}" height="{MAP_H}" fill="#eef5f7"/>',
        ]
        svg.extend(tile_elems)

        # Subtle overlay tint if tiles loaded so pins pop clearly
        if tile_elems:
            svg.append(f'<rect x="{ML}" y="{MT}" width="{MAP_W}" height="{MAP_H}" fill="#ffffff" fill-opacity="0.14"/>')

        # Uncertainty circle around center
        svg.append(
            f'<circle cx="{cx}" cy="{cy}" r="{r_px:.1f}" fill="#0284c7" fill-opacity="0.12" '
            f'stroke="#0369a1" stroke-width="2" stroke-dasharray="6,4"/>'
        )

        # Connector lines + numbered pins (T1..T5, H1..H5, S1..S5)
        groups_meta = [
            ("schools", "#d97706", "S", "教育（學校）"),
            ("hospitals", "#dc2626", "H", "醫療（醫院）"),
            ("transit_mrt", "#0f766e", "T", "交通（捷運）"),
        ]
        # Draw subtle connector lines first
        for grp, color, _pfx, _lbl in groups_meta:
            for it in data[grp]:
                px, py = proj(float(it["lat"]), float(it["lon"]))
                svg.append(f'<line x1="{cx}" y1="{cy}" x2="{px}" y2="{py}" stroke="{color}" stroke-opacity="0.38" stroke-width="1.3" stroke-dasharray="2,2"/>')

        # Draw numbered pins with drop shadow (zero text clutter on the map!)
        for grp, color, pfx, _lbl in groups_meta:
            for idx, it in enumerate(data[grp], start=1):
                px, py = proj(float(it["lat"]), float(it["lon"]))
                code_lbl = f"{pfx}{idx}"
                svg.append(
                    f'<g filter="url(#pin-shadow)">'
                    f'<circle cx="{px}" cy="{py}" r="11" fill="{color}" stroke="#ffffff" stroke-width="2"/>'
                    f'<text x="{px}" y="{py+3.5}" text-anchor="middle" font-size="9.5" font-weight="800" fill="#ffffff">{code_lbl}</text>'
                    f'</g>'
                )

        # Center pin (dark navy bullseye)
        svg.append(
            f'<g filter="url(#pin-shadow)">'
            f'<circle cx="{cx}" cy="{cy}" r="11" fill="#0c4a5a" stroke="#ffffff" stroke-width="2.5"/>'
            f'<circle cx="{cx}" cy="{cy}" r="3.5" fill="#ffffff"/>'
            f'</g>'
        )

        # North arrow (top-right inside map)
        nx, ny = ML + MAP_W - 26, MT + 26
        svg.append(f'<circle cx="{nx}" cy="{ny}" r="15" fill="#ffffff" fill-opacity="0.88" stroke="#cbd5e1"/>')
        svg.append(f'<polygon points="{nx},{ny-9} {nx-4.5},{ny+4} {nx},{ny+1} {nx+4.5},{ny+4}" fill="#0c4a5a"/>')
        svg.append(f'<text x="{nx}" y="{ny+12}" text-anchor="middle" font-size="8" font-weight="700" fill="#334155">N</text>')

        # Scale bar (bottom-left inside map)
        sx, sy = ML + 14, MT + MAP_H - 18
        svg.append(f'<rect x="{sx-6}" y="{sy-16}" width="{scale_px+16}" height="24" rx="4" fill="#ffffff" fill-opacity="0.9"/>')
        svg.append(f'<line x1="{sx}" y1="{sy}" x2="{sx+scale_px}" y2="{sy}" stroke="#0f172a" stroke-width="2.2"/>')
        svg.append(f'<line x1="{sx}" y1="{sy-4}" x2="{sx}" y2="{sy+2}" stroke="#0f172a" stroke-width="2"/>')
        svg.append(f'<line x1="{sx+scale_px}" y1="{sy-4}" x2="{sx+scale_px}" y2="{sy+2}" stroke="#0f172a" stroke-width="2"/>')
        svg.append(f'<text x="{sx + scale_px/2}" y="{sy-5}" text-anchor="middle" font-size="10" font-weight="700" fill="#0f172a">{scale_txt}</text>')

        svg.append("</g>")  # end map clip
        svg.append(f'<rect x="{ML}" y="{MT}" width="{MAP_W}" height="{MAP_H}" fill="none" stroke="#cbd5e1" stroke-width="1.2" rx="8"/>')

        # Right-hand clean numbered index panel (zero overlap, shows all POIs!)
        svg.append(f'<rect x="{SIDE_X}" y="{MT}" width="{W - SIDE_X - 14}" height="{MAP_H}" fill="#f8fafc" stroke="#e2e8f0" rx="8"/>')
        cur_y = MT + 22
        svg.append(f'<circle cx="{SIDE_X+14}" cy="{cur_y-4}" r="6" fill="#0c4a5a"/><text x="{SIDE_X+26}" y="{cur_y}" font-size="11.5" font-weight="700" fill="#0c4a5a">查詢中心（±{int(unc_m):,}m）</text>')
        cur_y += 22

        for grp, color, pfx, heading in reversed(groups_meta):
            svg.append(f'<text x="{SIDE_X+10}" y="{cur_y}" font-size="12" font-weight="700" fill="{color}">■ {heading}</text>')
            cur_y += 17
            for idx, it in enumerate(data[grp], start=1):
                nm = str(it["name"])
                if len(nm) > 11:
                    nm = nm[:10] + "…"
                svg.append(
                    f'<text x="{SIDE_X+12}" y="{cur_y}" font-size="10.5" font-weight="700" fill="{color}">{pfx}{idx}</text>'
                    f'<text x="{SIDE_X+34}" y="{cur_y}" font-size="10.5" fill="#1e293b">{escape(nm)}</text>'
                    f'<text x="{W-22}" y="{cur_y}" text-anchor="end" font-size="10.5" font-weight="600" fill="#475569">{it["distance_km"]}km</text>'
                )
                cur_y += 17
            cur_y += 10

        svg.append("</svg>")
        return 200, "\n".join(svg)

    def summary(self) -> dict[str, Any]:
        ready = self._ensure_loaded()
        return {
            "enabled": ready,
            "live_model_ready": ready,
            "experiment_status": "PROVISIONAL_PILOT",
            "gate_status": "PENDING_G1_DATE_SEMANTICS_G3_OWNER_APPROVAL_G5_SPATIAL_REVIEW",
            "model_label": "ML Pilot v0.3（XGBoost + 空間距離 + Mondrian 90% 區間 + TreeSHAP）",
            "load_error": self._load_error,
            "benchmark": DEFAULT_BENCHMARK_SUMMARY,
            "mondrian_q": self._bundle["mondrian_q"] if ready and self._bundle else {},
            "disclaimer": NON_CAUSAL_DISCLAIMER,
        }

    def estimate(self, req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if not self._ensure_loaded() or self._bundle is None:
            return 503, {
                "status": "unavailable",
                "code": "MODEL_ARTIFACT_NOT_BUILT",
                "message": "本機尚未建立 v0.3 前導模型檔，請執行 `python -m app.xai_pilot --build` 後重試。",
                "disclaimer": NON_CAUSAL_DISCLAIMER,
            }

        district = str(req.get("district") or "").strip()
        btype = str(req.get("building_type") or "").strip()
        if not district or btype not in ALLOWED_BUILDING_TYPES:
            return 400, {
                "status": "invalid_input",
                "message": "請選擇有效的臺中市行政區與建物型態（住宅大樓、華廈、公寓、透天厝）。",
            }

        area_ping = float(req.get("area_ping") or 35.0)
        b_area = max(10.0, min(area_ping * PING_TO_M2, 1000.0))
        assumptions: list[str] = []

        land_ping_raw = req.get("land_area_ping")
        if land_ping_raw is not None and float(land_ping_raw) > 0:
            l_area = float(land_ping_raw) * PING_TO_M2
        else:
            ratio = self._bundle["land_ratio_medians"].get(btype, 0.25)
            l_area = round(b_area * ratio, 2)
            assumptions.append(f"土地持分未輸入，依{btype}歷史中位比例推估約 {l_area / PING_TO_M2:.1f} 坪")

        age = float(req["age_years"]) if req.get("age_years") is not None else float("nan")
        rooms = float(req.get("rooms") if req.get("rooms") is not None else 3)
        halls = float(req.get("halls") if req.get("halls") is not None else 2)
        baths = float(req.get("baths") if req.get("baths") is not None else 2)

        if btype == "透天厝":
            t_floors = float(req.get("total_floors") or 4)
            tr_floor = float("nan")
        else:
            t_floors = float(req.get("total_floors") or (15 if btype == "住宅大樓" else (8 if btype == "華廈" else 5)))
            tr_floor = float(req.get("transfer_floor") or max(2.0, round(t_floors / 2)))
            if tr_floor > t_floors:
                tr_floor = t_floors

        has_parking = 1 if bool(req.get("has_parking", True)) else 0
        p_type = str(req.get("parking_type") or ("坡道平面" if has_parking else "NONE"))
        p_area_val = 28.0 if has_parking else 0.0
        has_mgmt = 1 if (req.get("has_management") if req.get("has_management") is not None else (btype in ("住宅大樓", "華廈"))) else 0
        urban_zoning = str(req.get("urban_zoning") or "住")

        spatial = self._resolve_location_and_pois(district, req.get("road_segment"))
        if req.get("road_segment") and not spatial["loc_is_road_matched"]:
            assumptions.append(f"路段「{req.get('road_segment')}」未命中臺中路網，改以{district}中心點估算")

        row_df = pd.DataFrame([{
            "building_area_m2": b_area,
            "land_area_m2": l_area,
            "rooms": rooms,
            "halls": halls,
            "baths": baths,
            "age_years": age,
            "age_missing": 1 if math.isnan(age) else 0,
            "total_floors": t_floors,
            "floors_missing": 0,
            "transfer_floor": tr_floor,
            "has_parking": has_parking,
            "has_management": has_mgmt,
            "has_partition": 1,
            "is_blank_remark": 1,
            "area_to_land_ratio": min(b_area / max(l_area, 1.0), 50.0),
            "area_per_room": b_area / max(rooms + halls + baths, 1.0),
            "floor_ratio": (tr_floor / t_floors) if (not math.isnan(tr_floor) and t_floors > 0) else float("nan"),
            "is_high_rise": 1 if t_floors >= 10 else 0,
            "is_top_floor": 1 if (not math.isnan(tr_floor) and t_floors >= 3 and abs(tr_floor - t_floors) < 1e-6) else 0,
            "parking_area_ratio": min(p_area_val / max(b_area, 1.0), 0.8),
            "dist_nearest_mrt_km": spatial["dist_nearest_mrt_km"],
            "dist_nearest_hospital_km": spatial["dist_nearest_hospital_km"],
            "dist_nearest_school_km": spatial["dist_nearest_school_km"],
            "mrt_within_1km": float(spatial["mrt_within_1km"]),
            "hospitals_within_2km": float(spatial["hospitals_within_2km"]),
            "schools_within_1km": float(spatial["schools_within_1km"]),
            "loc_uncertainty_m": float(spatial["loc_uncertainty_m"]),
            "loc_is_road_matched": float(spatial["loc_is_road_matched"]),
            "district": district,
            "building_type": btype,
            "parking_type": p_type,
            "urban_zoning": urban_zoning,
        }])

        pipe = self._bundle["pipeline"]
        log_pred = float(pipe.predict(row_df[list(ALL_FEATURES)])[0])
        pred_ntd = float(np.expm1(log_pred))

        q = float(self._bundle["mondrian_q"].get(btype, self._bundle["mondrian_q"]["__global__"]))
        lo_ntd = float(np.expm1(max(log_pred - q, 0.0)))
        hi_ntd = float(np.expm1(log_pred + q))

        X_one = pipe.named_steps["pre"].transform(row_df[list(ALL_FEATURES)])
        sv = self._explainer.shap_values(X_one)[0]
        feat_names = self._bundle["feature_names_out"]

        grouped: dict[str, float] = defaultdict(float)
        for j, fname in enumerate(feat_names):
            if fname.startswith("num__"):
                orig = fname[len("num__"):]
            elif fname.startswith("cat__"):
                rest = fname[len("cat__"):]
                orig = next((c for c in CATEGORICAL_FEATURES if rest.startswith(c + "_")), rest)
            else:
                orig = fname
            grouped[orig] += float(sv[j])

        ranked = sorted(grouped.items(), key=lambda kv: abs(kv[1]), reverse=True)[:6]
        factors = [
            {
                "feature": k,
                "label": FEATURE_LABELS_ZH.get(k, k),
                "shap_log": round(v, 4),
                "direction": "up" if v >= 0 else "down",
                "approx_ntd_impact": round(pred_ntd * (1.0 - math.exp(-v)), 0),
                "approx_pct_impact": round(math.expm1(abs(v)) * 100.0 * (1 if v >= 0 else -1), 1),
            }
            for k, v in ranked
        ]

        return 200, {
            "status": "provisional_estimate",
            "experiment_status": "PROVISIONAL_PILOT",
            "model_label": "ML Pilot v0.3（XGBoost + 捷運／醫院／學校距離 + Mondrian 90% 區間）",
            "predicted_total_ntd": round(pred_ntd, 0),
            "predicted_unit_ntd_per_ping": round(pred_ntd / max(area_ping, 1.0), 0),
            "mondrian_90_interval_ntd": [round(lo_ntd, 0), round(hi_ntd, 0)],
            "mondrian_group": btype,
            "spatial_context": spatial,
            "top_factors": factors,
            "assumptions": assumptions,
            "benchmark": self._bundle.get("benchmark", DEFAULT_BENCHMARK_SUMMARY),
            "disclaimer": NON_CAUSAL_DISCLAIMER,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Build ML Pilot v0.3 XAI bundle for Dashboard.")
    parser.add_argument("--build", action="store_true", help="Train and export models/ml-pilot-v03-xai-bundle.joblib")
    args = parser.parse_args()
    if args.build:
        out = build_xai_bundle()
        print(f"Built v0.3 XAI bundle: {out}")
