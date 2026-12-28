FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    DROPHAMMER_DATA_DIR=/data \
    DROPHAMMER_HOST=0.0.0.0 \
    DROPHAMMER_PORT=8668

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY run.py ./

VOLUME ["/data"]
EXPOSE 8668

CMD ["python", "run.py"]
