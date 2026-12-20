FROM python:3.12-slim-bookworm

RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app/ .

ENV DATA_DIR=/data PORT=8090 PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8090
CMD ["python", "server.py"]
