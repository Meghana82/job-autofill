# Official Playwright image already has Chromium + all system dependencies
FROM mcr.microsoft.com/playwright/python:v1.44.0-jammy

WORKDIR /app

# Install Python dependencies first (cached layer)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt gunicorn

# Copy source
COPY . .

# Railway injects $PORT; default to 8080 for local docker run
ENV PORT=8080
EXPOSE 8080

# Single worker (sessions are in-process memory), 5-min timeout for long scans
CMD gunicorn src.web_app:app \
    --bind "0.0.0.0:${PORT}" \
    --workers 1 \
    --threads 8 \
    --timeout 300 \
    --access-logfile -
