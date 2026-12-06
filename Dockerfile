FROM python:3.12-slim

# Pin ordpresse to UID/GID 999 before apt-get creates system users (dbus/avahi/etc.)
# so bind-mounted /app/data retains writable ownership across rebuilds.
RUN groupadd -r -g 999 ordpresse && \
    useradd -r -u 999 -g ordpresse -d /app -s /usr/sbin/nologin ordpresse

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

# Create persistent data directories and set ownership
RUN mkdir -p /app/data/raw /app/data/output && \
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
