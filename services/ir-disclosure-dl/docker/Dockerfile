FROM python:3.12-slim
WORKDIR /app
# ビルドはリポジトリのルートを起点にする（common/lakestoreを取り込む）。
COPY services/ir-disclosure-dl/requirements.txt .
COPY common/lakestore/requirements.txt lakestore-requirements.txt
RUN pip install --no-cache-dir -r requirements.txt -r lakestore-requirements.txt
COPY common/lakestore/lakestore ./lakestore
COPY services/ir-disclosure-dl/scripts/db.py services/ir-disclosure-dl/scripts/http_client.py \
     services/ir-disclosure-dl/scripts/tdnet_client.py services/ir-disclosure-dl/scripts/jpx_disclosure_client.py \
     services/ir-disclosure-dl/scripts/status_report.py services/ir-disclosure-dl/scripts/run_daily.py \
     services/ir-disclosure-dl/scripts/backfill_reit.py services/ir-disclosure-dl/scripts/backfill_tanshin.py \
     services/ir-disclosure-dl/scripts/promote_staging.py services/ir-disclosure-dl/scripts/manifest.py ./
COPY services/ir-disclosure-dl/seed/edinet_common_stock_issuers.csv services/ir-disclosure-dl/seed/edinet_reit_issuers.csv seed/
ENTRYPOINT ["python3", "run_daily.py"]
