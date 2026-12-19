# A1 MVP — FastAPI + Web Dashboard（`DESCRIPTIVE_ONLY`）

本目錄提供單一鎖定快照（臺中市 115 Q3 實價登錄買賣 CSV）之確定性描述性比較 Web Dashboard 骨架，直接複用 `docs/research/scripts/snapshot_loader.py`（PR #49）與 `compare_housing_markets.py`（PR #50）。

## 邊界說明
- **目前模式**：`DESCRIPTIVE_ONLY`（無 LLM 算數、無日期篩選、無 ML 估價、無 SHAP、無 GIS）。
- **『民國年月』語義仍為 `UNKNOWN`**，因此不支援依交易日期篩選。
- **GIS／XAI／RAG** 均維持未啟用預留區，待各自 Gate 與 PR #54／#56 合併後接入。

## 啟動方式

1. 安裝相依套件（若尚未安裝）：
   ```powershell
   pip install -r requirements-app.txt
   ```
2. 放置經 SHA-256 驗證之鎖定快照至 `data/raw/taichung/taichung-115q3-pinned.csv`（或設定環境變數 `THIA_SNAPSHOT_CSV`）：
   - 官方下載 URL：`https://newdatacenter.taichung.gov.tw/api/v1/no-auth/resource.download?rid=1095e2c3-4ccc-4766-b1ce-98aa2ddf0204`
   - 預期 SHA-256：`6efc5b049e1e64cf438ac36fd243ae7eb92a98ba851f5d8e0cf71134b6142eac`
3. 啟動伺服器：
   ```powershell
   python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
   ```
4. 開啟瀏覽器：`http://127.0.0.1:8000`（API 文件：`http://127.0.0.1:8000/docs`）。

## 測試
```powershell
python -m unittest tests.test_a1_api -v
```
