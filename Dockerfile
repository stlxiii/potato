# EXTRAS=dev (dev/run-dev.sh) adds pytest and Playwright for the test copy, before the code so they
# stay cached; the published image is built without it and has neither.
ARG EXTRAS=none

FROM python:3.13-slim AS system

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV DATA_ROOT=/data
# Unraid's convention: run as nobody:users and create files the way its shares expect
ENV PUID=99 PGID=100 UMASK=000
# Scratch space for shrinking videos: map it to the cache drive
ENV POTATO_WORK=/work

WORKDIR /app

# ffmpeg (with x265 and SVT-AV1) does the potato shrinking. The graphics drivers let it encode on a
# graphics chip when one is passed to the container: Intel (iHD, and its non-free build that 6th-10th
# gen chips need to encode; i965 for older ones) and AMD (Mesa). NVIDIA's come from its runtime.
RUN sed -i 's/^Components: main$/Components: main non-free/' /etc/apt/sources.list.d/debian.sources \
 && apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    intel-media-va-driver-non-free i965-va-driver-shaders mesa-va-drivers \
 && rm -rf /var/lib/apt/lists/*
ENV NVIDIA_DRIVER_CAPABILITIES=compute,video,utility

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

FROM system AS extras-none

FROM system AS extras-dev
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
COPY requirements-dev.txt dev/requirements-pages.txt /tmp/req/
RUN pip install --no-cache-dir "$(grep "^pytest==" /tmp/req/requirements-dev.txt)" -r /tmp/req/requirements-pages.txt \
 && playwright install --with-deps --only-shell chromium webkit \
 && chmod -R a+rX /opt/playwright \
 && rm -rf /var/lib/apt/lists/* /tmp/req

FROM extras-${EXTRAS}

COPY app.py db.py settings.py volumes.py merging.py texts.py media.py presets.py hardware.py worker.py detect.py run.py check_delete_isolation.py ./
COPY templates templates
COPY static static

RUN mkdir -p /data

EXPOSE 5000

ENV POTATO_DB=/config/potato.db
RUN mkdir -p /config && python check_delete_isolation.py

CMD ["python", "run.py"]