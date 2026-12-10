FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    DISPLAY=:99

WORKDIR /app

# Install Xvfb + x11vnc + noVNC for headed Chrome & manual MFA on VPS (ADR-009)
RUN apt-get update && apt-get install -y --no-install-recommends \
    xvfb x11vnc novnc websockify \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies and real Chrome (with system deps)
COPY requirements.txt .
RUN pip install --default-timeout=100 --no-cache-dir -r requirements.txt \
    && (playwright install --with-deps chrome || playwright install --with-deps chromium) \
    && chmod -R o+rx /ms-playwright

# Copy application code and migrations
COPY alembic.ini .
COPY alembic ./alembic
COPY app ./app
COPY scripts ./scripts

# Create non-root user and restricted secrets/profile directory
RUN useradd --create-home --shell /usr/sbin/nologin appuser \
    && mkdir -p /app/secrets/chrome_profile \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

CMD ["sh", "-c", "rm -f /tmp/.X99-lock /tmp/.X11-unix/X99 && Xvfb :99 -screen 0 1024x768x24 -nolisten tcp & sleep 1 && alembic upgrade head && exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1"]
