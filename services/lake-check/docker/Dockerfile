FROM python:3.12-slim

WORKDIR /app
# ビルドはリポジトリのルートを起点にする（common/lakestoreを取り込む）。
COPY common/lakestore/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY common/lakestore/lakestore ./lakestore
COPY services/lake-check/scripts/lake_check.py .

ENTRYPOINT ["python3", "lake_check.py"]
