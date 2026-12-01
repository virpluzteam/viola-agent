# viola agent image: runs `viola serve` (Twilio webhook, /v1/*, /health) on port 8900.
#
# Build from the repository root:
#   docker build -t viola .
#
# Optional extra MCP package, installed with pip:
#   --build-arg MCP_PACKAGE=your-mcp-pkg==1.0.0
#
# All persistent data (config.json, workspace, media, SQLite, ContentSid map) lives in
# the /data volume. Deployment settings come from the environment (.env via compose).

FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

# curl: healthcheck. ffmpeg: voice-note transcoding. bubblewrap: optional exec sandbox
# (tools.exec sandbox "bwrap"; needs extra container privileges, off by default).
RUN apt-get update && \
    apt-get install -y --no-install-recommends curl ca-certificates git bubblewrap ffmpeg && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies first (cached layer)
COPY pyproject.toml README.md LICENSE ./
RUN mkdir -p viola && touch viola/__init__.py && \
    uv pip install --system --no-cache . && \
    rm -rf viola

# Copy the full source and install
COPY viola/ viola/
RUN uv pip install --system --no-cache ".[twilio]"

ARG MCP_PACKAGE=""
RUN if [ -n "$MCP_PACKAGE" ]; then uv pip install --system --no-cache "$MCP_PACKAGE"; fi

# Non-root user and the data directory
RUN useradd -m -u 1000 -s /bin/bash viola && \
    mkdir -p /data && \
    chown -R viola:viola /home/viola /app /data

COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN sed -i 's/\r$//' /usr/local/bin/entrypoint.sh && chmod +x /usr/local/bin/entrypoint.sh

USER viola
ENV HOME=/home/viola \
    VIOLA_DATA_DIR=/data \
    PYTHONUNBUFFERED=1

VOLUME ["/data"]
EXPOSE 8900

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8900/health || exit 1

ENTRYPOINT ["entrypoint.sh"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8900"]
