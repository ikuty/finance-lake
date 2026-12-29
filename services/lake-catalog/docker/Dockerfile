FROM python:3.12-slim

WORKDIR /app
# ビルドはリポジトリのルートを起点にする（common/lakestoreを取り込む）。
COPY services/lake-catalog/requirements.txt .
COPY common/lakestore/requirements.txt lakestore-requirements.txt
RUN pip install --no-cache-dir -r requirements.txt -r lakestore-requirements.txt
# DuckDBの拡張は実行時に取りに行かないよう、イメージに入れる。
RUN python3 -c "import duckdb; c = duckdb.connect(); [c.execute('INSTALL ' + e) for e in ('ducklake', 'postgres', 'httpfs')]"
COPY common/lakestore/lakestore ./lakestore
COPY services/lake-catalog/scripts/catalog.py .

ENTRYPOINT ["python3", "catalog.py"]
