# Queue service image (API + workers share it). Builds on the same base/pins as the pipeline's own Dockerfile.
# docker build -f Dockerfile.app -t voice-queue .          (add --build-arg WITH_PDF=1 for Chromium/PDF output)
FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
ARG WITH_PDF=0
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl \
    && if [ "$WITH_PDF" = "1" ]; then apt-get install -y --no-install-recommends chromium nodejs npm libasound2 libatk-bridge2.0-0 \
         libatk1.0-0 libcups2 libdbus-1-3 libdrm2 libgbm1 libgtk-3-0 libnspr4 libnss3 libu2f-udev libvulkan1 libxcomposite1 \
         libxdamage1 libxfixes3 libxkbcommon0 libxrandr2 xdg-utils && npm install --prefix /opt/playwright playwright@1.54.2; fi \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt requirements-app.txt constraints.txt /app/
RUN pip install -r requirements.txt -r requirements-app.txt -c constraints.txt
COPY service /app/service
COPY app /app/app
RUN useradd --create-home --uid 10001 vq && mkdir -p /data && chown vq /data
USER vq
ENV DJANGO_SETTINGS_MODULE=config.settings.service VQ_DATA_DIR=/data/queue VNS_DATA_DIR=/data/pipeline \
    VQ_PIPELINE_SERVICE_DIR=/app/service
EXPOSE 8080
CMD ["uvicorn", "app.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8080", "--workers", "2"]
