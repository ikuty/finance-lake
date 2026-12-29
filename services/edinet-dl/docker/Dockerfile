FROM python:3.12-slim

WORKDIR /app
# ビルドはリポジトリのルートを起点にする（common/lakestoreを取り込む）。
COPY services/edinet-dl/requirements.txt .
COPY common/lakestore/requirements.txt lakestore-requirements.txt
RUN pip install --no-cache-dir -r requirements.txt -r lakestore-requirements.txt
COPY common/lakestore/lakestore ./lakestore
COPY services/edinet-dl/scripts/fetch_documents.py services/edinet-dl/scripts/backfill_report.py ./
COPY services/edinet-dl/seed/edinet_etf_fund_issuers.csv seed/edinet_etf_fund_issuers.csv

ENTRYPOINT ["python3", "fetch_documents.py"]
