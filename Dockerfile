FROM python:3.12-slim

# Install system dependencies including dictzip and headless Chromium for FXL EPUB rendering
RUN apt-get update && apt-get install -y --no-install-recommends \
    dictzip \
    curl \
    chromium \
    fonts-liberation \
    fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Copy project files and source code
COPY pyproject.toml README.md MANIFEST.in ./
COPY src/ ./src/

RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir .

# Create non-root user and persistent data directories
RUN groupadd -r ordpresse && \
    useradd -r -g ordpresse -d /app -s /usr/sbin/nologin ordpresse && \
    mkdir -p /app/data/raw /app/data/output && \
    chown -R ordpresse:ordpresse /app

ENV ORDPRESSE_DATA_DIR=/app/data
ENV PORT=8088
ENV HOST=0.0.0.0
ENV CHROMIUM_EXECUTABLE_PATH=/usr/bin/chromium

USER ordpresse

EXPOSE 8088

HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:8088/health || exit 1

CMD ["ordpresse", "serve", "--host", "0.0.0.0", "--port", "8088"]
