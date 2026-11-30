FROM python:3.12-slim

WORKDIR /app

COPY server/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY server/ ./

ENV TZ=Asia/Shanghai
ENV TRACETOGETHER_DB=/data/tracetogether.db
ENV TRACETOGETHER_INGEST_TOKEN=dev-ingest-token
EXPOSE 8787

VOLUME ["/data"]

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8787"]
