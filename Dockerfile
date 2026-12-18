FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data \
    PORT=8080

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates tini curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt ./requirements.txt
RUN python -m pip install --upgrade pip \
    && python -m pip install -r requirements.txt

COPY app ./app
RUN mkdir -p ./app/assets/fonts \
    && curl -fL --retry 3 https://raw.githubusercontent.com/googlefonts/zain/main/Fonts/TTF/Zain-Regular.ttf -o ./app/assets/fonts/Zain-Regular.ttf \
    && curl -fL --retry 3 https://raw.githubusercontent.com/googlefonts/zain/main/Fonts/TTF/Zain-Bold.ttf -o ./app/assets/fonts/Zain-Bold.ttf \
    && curl -fL --retry 3 https://raw.githubusercontent.com/googlefonts/zain/main/OFL.txt -o ./app/assets/fonts/OFL.txt \
    && mkdir -p ./app/static/fonts /data/logs /data/hls /data/logos \
    && cp ./app/assets/fonts/* ./app/static/fonts/

EXPOSE 8080
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080} --proxy-headers --forwarded-allow-ips='*'"]
