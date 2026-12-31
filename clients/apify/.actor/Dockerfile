# Built from the repository root (dockerContextDir), so the Actor runs Calotype's own
# capture engine and not a copy. The tag must match playwright in requirements.txt.
FROM mcr.microsoft.com/playwright/python:v1.65.2-noble

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app
COPY clients/apify/requirements.txt ./
RUN pip install --break-system-packages -r requirements.txt

# Only the engine: no API, no billing, no site.
COPY calotype/__init__.py calotype/capture.py calotype/banners.py calotype/egress.py \
     calotype/logs.py calotype/params.py calotype/ssrf.py ./calotype/
COPY clients/apify/src ./src

USER pwuser
CMD ["python", "-m", "src"]
