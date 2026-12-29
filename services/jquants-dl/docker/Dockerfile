FROM python:3.12-slim

WORKDIR /app
# ビルドはリポジトリのルートを起点にする（common/lakestoreを取り込む）。
COPY services/jquants-dl/requirements.txt .
COPY common/lakestore/requirements.txt lakestore-requirements.txt
RUN pip install --no-cache-dir -r requirements.txt -r lakestore-requirements.txt
COPY common/lakestore/lakestore ./lakestore
COPY services/jquants-dl/scripts/fetch_jquants_data.py .

ENTRYPOINT ["python3", "fetch_jquants_data.py"]
