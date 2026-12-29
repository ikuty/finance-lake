FROM python:3.12-slim

WORKDIR /app
# ビルドはリポジトリのルートを起点にする（common/lakestoreを取り込む）。
COPY services/jpx-daily-pdf-dl/requirements.txt .
COPY common/lakestore/requirements.txt lakestore-requirements.txt
RUN pip install --no-cache-dir -r requirements.txt -r lakestore-requirements.txt
COPY common/lakestore/lakestore ./lakestore
COPY services/jpx-daily-pdf-dl/scripts/fetch_jpx_daily.py services/jpx-daily-pdf-dl/scripts/backfill_report.py ./

ENTRYPOINT ["python3", "fetch_jpx_daily.py"]
