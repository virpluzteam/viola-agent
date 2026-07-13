# Build from repository root (ARTELAND monorepo):
#   docker build -f viola-agent/Dockerfile .
#
# Paths below assume context is the repo root, not ``viola-agent/``.
#
# To install an MCP package from outside the monorepo, pass --build-arg:
#   --build-arg MCP_PACKAGE=/path/to/local/pkg   (COPY'd in below)
#   --build-arg MCP_PACKAGE=your-mcp-pkg==1.0.0  (installed from PyPI/index)
#   omit or leave empty to skip (viola-agent runs standalone without MCP)

FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

# Install Node.js 20 for the WhatsApp bridge
RUN apt-get update && \
    apt-get install -y --no-install-recommends curl ca-certificates gnupg git bubblewrap openssh-client ffmpeg && \
    mkdir -p /etc/apt/keyrings && \
    curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key | gpg --dearmor -o /etc/apt/keyrings/nodesource.gpg && \
    echo "deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_20.x nodistro main" > /etc/apt/sources.list.d/nodesource.list && \
    apt-get update && \
    apt-get install -y --no-install-recommends nodejs && \
    apt-get purge -y gnupg && \
    apt-get autoremove -y && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies first (cached layer)
COPY viola-agent/pyproject.toml viola-agent/README.md viola-agent/LICENSE ./
RUN mkdir -p viola bridge && touch viola/__init__.py && \
    uv pip install --system --no-cache . && \
    rm -rf viola bridge

# Copy the full source and install
COPY viola-agent/viola/ viola/
COPY viola-agent/bridge/ bridge/
COPY viola-agent/main.py ./
RUN uv pip install --system --no-cache ".[api,twilio,whatsapp_webhook,pdf]"

# MCP package — injected at build time via ARG; omit to build a standalone image.
# Monorepo default: --build-arg MCP_PACKAGE=./mcp_service/mcp_backend (local path)
# External backend:  --build-arg MCP_PACKAGE=your-mcp-pkg==1.2.3       (PyPI/index)
ARG MCP_PACKAGE=""
COPY mcp_service/mcp_backend /opt/mcp_backend_default
RUN if [ -n "$MCP_PACKAGE" ]; then \
      uv pip install --system --no-cache "$MCP_PACKAGE"; \
    else \
      uv pip install --system --no-cache /opt/mcp_backend_default; \
    fi && \
    rm -rf /opt/mcp_backend_default

# Build the WhatsApp bridge
WORKDIR /app/bridge
RUN git config --global --add url."https://github.com/".insteadOf ssh://git@github.com/ && \
    git config --global --add url."https://github.com/".insteadOf git@github.com: && \
    npm install && npm run build
WORKDIR /app

# Create non-root user and config directory
RUN useradd -m -u 1000 -s /bin/bash viola && \
    mkdir -p /home/viola/.viola && \
    chown -R viola:viola /home/viola /app

COPY viola-agent/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN sed -i 's/\r$//' /usr/local/bin/entrypoint.sh && chmod +x /usr/local/bin/entrypoint.sh

USER viola
ENV HOME=/home/viola

# Gateway default port
EXPOSE 18790

ENTRYPOINT ["entrypoint.sh"]
CMD ["status"]
