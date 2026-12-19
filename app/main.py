"""FastAPI application for Taiwan Housing Intelligence Agent (Dashboard + Dify-ready OpenAPI Tools)."""
from __future__ import annotations

import os
from html import escape
from pathlib import Path
from typing import Literal
from urllib.parse import urlencode

from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.parser import parse_explicit_query
from app.service import HousingDashboardService
from app.xai_pilot import XaiPilotService

STATIC_DIR = Path(__file__).resolve().parent / "static"


class ParseRequest(BaseModel):
    query_text: str = Field(
        default="",
        max_length=500,
        description="使用者白話購屋查詢文字（系統只抽取明確條件，絕不自行猜測缺漏欄位）。",
        examples=["比較北屯與西屯三房住宅大樓，含車位，90-150平方公尺，預算1,500萬"],
    )


class CompareRequest(BaseModel):
    query_text: str = Field(default="", max_length=500, description="原始自然語言查詢（選填，用於安全拒答檢查與保守解析）。")
    view_mode: Literal["buyer", "analyst"] = Field(default="buyer", description="檢視視角：buyer（自住買方）或 analyst（市場分析師）。")
    release_key: str = Field(default="115q3", max_length=16, description="官方發布期別：110、111、112、113、114、115q1、115q2、115q3。")
    districts: list[str] | None = Field(default=None, description="臺中市行政區清單（1–2 區，例：['北屯區', '西屯區']）。")
    rooms: int | None = Field(default=None, ge=0, le=20, description="房間數（例：3）。")
    building_type: str | None = Field(default=None, description="建物型態：住宅大樓、華廈、公寓、透天厝。")
    parking: str | None = Field(default=None, description="車位條件：with（含車位）或 without（不含車位）。")
    area_min_m2: float | None = Field(default=None, ge=1.0, description="建物登記面積下限（平方公尺，1 坪 ≈ 3.305785 m²）。")
    area_max_m2: float | None = Field(default=None, ge=1.0, description="建物登記面積上限（平方公尺）。")
    budget_ntd: int | None = Field(default=None, ge=1, description="預算上限（新臺幣元，例：15000000 代表 1,500 萬）。")
    max_price_ntd: int | None = Field(default=None, ge=1, description="篩選總價上限（新臺幣元，選填）。")
    clarification_round: int = Field(default=0, ge=0, le=10, description="反問補齊輪次（0 起算，最多 2 輪後安全停止）。")


class XaiEstimateRequest(BaseModel):
    district: str = Field(..., min_length=2, max_length=16, description="臺中市行政區（例：北屯區、西屯區、南屯區）。")
    road_segment: str | None = Field(
        default=None,
        max_length=64,
        description="路段名稱（選填，例：文心路四段、文心南路；系統僅取 30 號區間／路段中心點估算距離並標註定位誤差，不保留單一門牌）。",
    )
    building_type: Literal["住宅大樓", "華廈", "公寓", "透天厝"] = Field(default="住宅大樓", description="建物型態。")
    area_ping: float = Field(default=35.0, ge=3.0, le=300.0, description="建物移轉總面積（坪）。")
    land_area_ping: float | None = Field(default=None, ge=0.5, le=300.0, description="土地持分面積（坪，選填；未填時依建物型態中位比例推估）。")
    age_years: float | None = Field(default=12.0, ge=0.0, le=100.0, description="屋齡（年）。")
    total_floors: int | None = Field(default=15, ge=1, le=80, description="建物總樓層數。")
    transfer_floor: int | None = Field(default=8, ge=1, le=80, description="物件所在樓層（透天厝可省略）。")
    rooms: int = Field(default=3, ge=0, le=20, description="房間數。")
    halls: int = Field(default=2, ge=0, le=10, description="客廳數。")
    baths: int = Field(default=2, ge=0, le=10, description="衛浴數。")
    has_parking: bool = Field(default=True, description="是否含車位。")
    parking_type: str | None = Field(default=None, description="車位類別（例：坡道平面、坡道機械，選填）。")
    has_management: bool | None = Field(default=None, description="有無管理組織（選填）。")
    urban_zoning: str | None = Field(default=None, description="都市土地使用分區（例：住、商，選填）。")


class RagSearchRequest(BaseModel):
    query: str = Field(
        ...,
        min_length=1,
        max_length=300,
        description="欲查詢的官方規則、稅制或實價登錄名詞問題（例：房地合一稅短期持有、車位拆算、信用管制）。",
    )
    as_of: str | None = Field(
        default=None,
        description="查詢基準日期（ISO YYYY-MM-DD，用於 CP05 有效日期過濾，例：2026-12-19）。",
    )
    top_k: int = Field(default=3, ge=1, le=10, description="最多回傳相關段落數（1–10）。")


class ComparablesRequest(BaseModel):
    district: str = Field(..., min_length=2, max_length=16, description="臺中市行政區（例：北屯區）。")
    building_type: Literal["住宅大樓", "華廈", "公寓", "透天厝"] = Field(default="住宅大樓", description="建物型態。")
    area_ping: float | None = Field(default=None, ge=3.0, le=300.0, description="目標建物坪數（與 area_m2 擇一填寫）。")
    area_m2: float | None = Field(default=None, ge=10.0, le=1000.0, description="目標建物平方公尺（與 area_ping 擇一填寫）。")
    rooms: int | None = Field(default=None, ge=0, le=20, description="房間數（選填）。")
    parking: Literal["with", "without"] | None = Field(default=None, description="車位條件：with 或 without（選填）。")
    target_price_ntd: int | None = Field(default=None, ge=1, description="參考開價或預算（新臺幣元，選填，用於相似度排序）。")
    release_key: str = Field(default="115q3", max_length=16, description="官方發布期別（預設 115q3）。")
    top_k: int = Field(default=5, ge=1, le=10, description="回傳最相近之去識別化可比案例筆數（1–10）。")


class NearbyAmenitiesRequest(BaseModel):
    district: str = Field(..., min_length=2, max_length=16, description="臺中市行政區（例：北屯區、西屯區、南屯區）。")
    road_segment: str | None = Field(
        default=None,
        max_length=64,
        description="路段名稱（選填，例：文心路四段、公益路二段；僅取 30 號區間／路段中心，不存單一門牌）。",
    )
    top_k: int = Field(default=5, ge=1, le=10, description="每類設施（捷運／醫院／學校）各自回傳筆數（預設 5）。")


def create_app(
    snapshot_path: str | Path | None = None,
    geojson_path: str | Path | None = None,
    rag_path: str | Path | None = None,
) -> FastAPI:
    app = FastAPI(
        title="Taiwan Housing Intelligence Agent — Deterministic Analytics & XAI Tools API",
        description=(
            "臺灣住宅公開實價登錄確定性分析、CP01 Evidence Gate、CP05 版本化法規 RAG 與 ML Pilot v0.3 XAI 工具 API。"
            "可直接將 `/openapi.json` 匯入 Dify 作為 Custom Tools；所有數值計算與證據雜湊皆由後端完成，禁止 LLM 自創數字。"
        ),
        version="0.3.0-dify-tools",
    )
    service = HousingDashboardService(
        snapshot_path=snapshot_path,
        geojson_path=geojson_path,
        rag_path=rag_path,
    )
    xai_service = XaiPilotService()
    app.state.service = service
    app.state.xai_service = xai_service

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    def index() -> Response:
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        token = os.environ.get("THIA_DIFY_CHATBOT_TOKEN", "").strip()
        base_url = os.environ.get("THIA_DIFY_BASE_URL", "https://udify.app").strip().rstrip("/")
        if token:
            tok_esc = escape(token, quote=True)
            url_esc = escape(base_url, quote=True)
            snippet = (
                f'<script>window.difyChatbotConfig={{token:"{tok_esc}",baseUrl:"{url_esc}"}};</script>\n'
                f'<script src="{url_esc}/embed.min.js" id="{tok_esc}" defer></script>\n'
                "</body>"
            )
            html = html.replace("</body>", snippet, 1)
        return HTMLResponse(content=html)

    @app.get(
        "/api/health",
        operation_id="get_system_health",
        tags=["System"],
        summary="檢查系統與資料快照健康狀態",
    )
    def health() -> dict:
        return service.health()

    @app.get(
        "/api/metadata",
        operation_id="get_system_metadata",
        tags=["System"],
        summary="取得系統支援的行政區、期別、建物型態與限制清單",
    )
    def metadata() -> dict:
        return service.metadata()

    @app.get(
        "/api/releases",
        operation_id="list_available_releases",
        tags=["Analytics"],
        summary="列出所有可用的臺中市實價登錄官方發布期別（110–115q3）",
    )
    def releases() -> dict:
        return service.list_releases()

    @app.post(
        "/api/parse",
        operation_id="parse_housing_query",
        tags=["Dify Tools"],
        summary="保守解析使用者白話購屋查詢條件（絕不猜測缺漏欄位）",
        description="將使用者自然語言拆解為結構化條件（行政區、房數、建物型態、車位、面積、預算），僅抽取明確提及項目。",
    )
    def parse(req: ParseRequest) -> dict:
        return parse_explicit_query(req.query_text)

    @app.post(
        "/api/compare",
        operation_id="compare_housing_districts",
        tags=["Dify Tools"],
        summary="比較臺中市兩區歷史實價登錄成交統計（含 CP01 Evidence Gate）",
        description="對指定官方發布期別執行確定性統計（筆數、中位數、P25–P75、符合預算占比）並通過 CP01 Evidence Gate 雜湊查核；遇保證獲利要求自動拒答。",
    )
    def compare(req: CompareRequest) -> dict:
        return service.compare(req.model_dump())

    @app.post(
        "/api/trend",
        operation_id="get_housing_price_trend",
        tags=["Dify Tools"],
        summary="查詢同區跨期（110–115q3）歷史價格趨勢（各期獨立計算、不混算）",
        description="分別對每一官方發布期別獨立計算中位數與四分位距，嚴守不跨年混算原則，並標註 n < 20 隱藏中位數。",
    )
    def trend(req: CompareRequest) -> dict:
        return service.trend(req.model_dump())

    @app.post(
        "/api/comparables",
        operation_id="find_comparable_transactions",
        tags=["Dify Tools"],
        summary="查詢同區最相近之去識別化歷史可比成交案例（不含門牌）",
        description="依行政區、建物型態、目標面積與選填開價／房數／車位條件，回傳 Top-K 去識別化歷史成交案例供買方比價參考。",
    )
    def comparables(req: ComparablesRequest) -> JSONResponse:
        status_code, payload = service.find_comparables(req.model_dump())
        return JSONResponse(status_code=status_code, content=payload)

    @app.get(
        "/api/gis/districts",
        operation_id="get_gis_district_boundaries",
        tags=["GIS"],
        summary="取得臺中 29 區粗尺度 GeoJSON 與各區醫療／學校統計",
    )
    def gis_districts() -> dict:
        return service.gis_districts()

    @app.post(
        "/api/gis/summary",
        operation_id="get_gis_district_summary",
        tags=["Dify Tools"],
        summary="計算全臺中 29 區在指定篩選條件下之成交分布摘要",
    )
    def gis_summary(req: CompareRequest) -> dict:
        return service.gis_summary(req.model_dump())

    @app.post(
        "/api/gis/nearby",
        operation_id="find_nearby_amenities",
        tags=["Dify Tools"],
        summary="查詢指定行政區／路段附近的捷運站、醫院與學校，並回傳可嵌入聊天室的地圖圖片網址",
        description="依 30 號區間／道路區段近似中心點（或行政區中心點回退），列出最近的臺中捷運綠線站、醫院與學校名稱及直線距離，並附帶可直接以 Markdown `![地圖](map_image_url)` 顯示的 SVG 分布圖網址與定位誤差半徑。",
    )
    def gis_nearby(req: NearbyAmenitiesRequest, request: Request) -> JSONResponse:
        status_code, payload = xai_service.nearby_amenities(
            req.district, road_segment=req.road_segment, top_k=req.top_k
        )
        if status_code == 200:
            scheme = request.headers.get("x-forwarded-proto") or request.url.scheme
            host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
            qs = urlencode({k: v for k, v in {"district": req.district, "road_segment": req.road_segment, "top_k": req.top_k, "v": "3"}.items() if v is not None})
            map_url = f"{scheme}://{host}/api/gis/nearby-map.svg?{qs}"
            payload["map_image_url"] = map_url
            payload["map_markdown"] = f"![{req.district}周邊交通醫療教育分布圖]({map_url})"
        return JSONResponse(status_code=status_code, content=payload)

    @app.get(
        "/api/gis/nearby-map.svg",
        include_in_schema=False,
    )
    def gis_nearby_map_svg(
        district: str = Query(..., min_length=2, max_length=16),
        road_segment: str | None = Query(default=None, max_length=64),
        top_k: int = Query(default=5, ge=1, le=10),
    ) -> Response:
        status_code, svg = xai_service.render_nearby_map_svg(district, road_segment=road_segment, top_k=top_k)
        return Response(content=svg, status_code=status_code, media_type="image/svg+xml", headers={"Cache-Control": "no-store"})

    @app.get(
        "/api/rag/sources",
        operation_id="list_official_rag_sources",
        tags=["RAG"],
        summary="列出所有已登錄的官方實價與稅制法規來源清單（CP05）",
    )
    def rag_sources() -> dict:
        return service.rag_sources()

    @app.get(
        "/api/rag/passage/{source_id}/{passage_id}",
        operation_id="get_official_rag_passage",
        tags=["RAG"],
        summary="依指定 source_id 與 passage_id 唯讀取得官方條文段落（含日期過濾）",
    )
    def rag_passage(
        source_id: str,
        passage_id: str,
        as_of: str | None = Query(default=None, description="ISO date YYYY-MM-DD for effective-date filtering"),
    ) -> JSONResponse:
        status_code, payload = service.rag_retrieve(source_id, passage_id, as_of=as_of)
        return JSONResponse(status_code=status_code, content=payload)

    @app.post(
        "/api/rag/search",
        operation_id="search_official_housing_rag",
        tags=["Dify Tools"],
        summary="以白話關鍵字檢索官方實價規則、稅制法規與信用管制條文（CP05）",
        description="對已登錄之官方條文與 FAQ 執行關鍵字／雙字詞檢索，並強制通過 CP05 雜湊與 as_of 有效日期檢查；所有結果附來源連結與 PROVISIONAL 標記。",
    )
    def rag_search(req: RagSearchRequest) -> JSONResponse:
        status_code, payload = service.rag_search(req.query, as_of=req.as_of, top_k=req.top_k)
        return JSONResponse(status_code=status_code, content=payload)

    @app.get(
        "/api/xai/summary",
        operation_id="get_xai_model_summary",
        tags=["XAI"],
        summary="取得 ML Pilot v0.3 前導模型狀態與驗證指標摘要（PROVISIONAL_PILOT）",
    )
    def xai_summary() -> dict:
        return xai_service.summary()

    @app.post(
        "/api/xai/estimate",
        operation_id="estimate_housing_price_xai",
        tags=["Dify Tools"],
        summary="執行 ML Pilot v0.3 房價試算、Mondrian 90% 區間、SHAP 歸因與空間距離（PROVISIONAL_PILOT）",
        description="使用前導 XGBoost v0.3 模型估算總價與依建物型態校準之 90% 區間，附最近捷運／醫院／學校距離、定位誤差半徑（±公尺）與 Top-6 非因果 SHAP 歸因。",
    )
    def xai_estimate(req: XaiEstimateRequest) -> JSONResponse:
        status_code, payload = xai_service.estimate(req.model_dump())
        return JSONResponse(status_code=status_code, content=payload)

    return app


app = create_app()
