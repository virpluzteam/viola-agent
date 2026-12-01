# Build from the repository root:
#   docker build .
#
# Optional extra MCP package, installed with pip:
#   --build-arg MCP_PACKAGE=your-mcp-pkg==1.0.0
# (Phase 6 of PLAN.md replaces this image: viola serve only.)

FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

RUN apt-get update && \
    apt-get install -y --no-install-recommends curl ca-certificates git bubblewrap openssh-client ffmpeg && \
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

# Create non-root user and config directory
RUN useradd -m -u 1000 -s /bin/bash viola && \
    mkdir -p /home/viola/.viola && \
    chown -R viola:viola /home/viola /app

COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN sed -i 's/\r$//' /usr/local/bin/entrypoint.sh && chmod +x /usr/local/bin/entrypoint.sh

USER viola
ENV HOME=/home/viola

# Gateway default port
EXPOSE 18790

ENTRYPOINT ["entrypoint.sh"]
CMD ["status"]
