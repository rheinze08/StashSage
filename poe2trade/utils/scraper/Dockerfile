FROM python:3.12-slim AS base

# SCRAPER_PERSISTENT_ROOT: audits refuse any report/progress path outside this
# directory, and refuse to run at all unless it is a mounted host directory.
# Anything written elsewhere is deleted with the container (`run --rm`).
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SCRAPER_OUTPUT_DIR=/app/output \
    SCRAPER_PERSISTENT_ROOT=/app/output \
    SCRAPER_REQUIRE_MOUNTED_ROOT=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY config.py main.py audit_divine_tail.py ./
COPY core ./core
COPY state ./state
COPY data ./data
COPY run-scrape.sh ./

RUN mkdir -p /app/output

FROM base AS cli

HEALTHCHECK --interval=1m --timeout=10s --start-period=10s --retries=3 \
    CMD python -c "import config; print(config.SEARCH_URL)"

ENTRYPOINT ["python", "main.py"]

FROM base AS gui

# Tk is compiled into the official Python image; these packages provide its
# runtime libraries plus a virtual X display and a browser-accessible VNC view.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libtcl8.6 \
        libtk8.6 \
        novnc \
        websockify \
        x11vnc \
        xvfb \
    && rm -rf /var/lib/apt/lists/*

COPY gui.py gui-entrypoint.sh gui-viewer.css ./
RUN cp -a /usr/share/novnc /app/novnc \
    && cp /app/gui-viewer.css /app/novnc/gui-viewer.css \
    && sed -i '/<\/head>/i <link rel="stylesheet" href="gui-viewer.css">' /app/novnc/vnc.html \
    && chmod +x /app/gui-entrypoint.sh

ENTRYPOINT ["/app/gui-entrypoint.sh"]
