# Build from repository root:
#   docker build -f agentic-ai/viola-agent/Dockerfile .
#
# Paths below assume context is the repo root, not ``agentic-ai/viola-agent/``.
#
# To install an MCP package from outside the monorepo, pass --build-arg:
#   --build-arg MCP_PACKAGE=/path/to/local/pkg   (COPY'd in below)
#   --build-arg MCP_PACKAGE=your-mcp-pkg==1.0.0  (installed from PyPI/index)
#   omit or leave empty to skip (viola-agent runs standalone without MCP)

FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

# Install Node.js 22 for the WhatsApp bridge
RUN apt-get update && \
    apt-get install -y --no-install-recommends curl ca-certificates gnupg git bubblewrap openssh-client ffmpeg && \
    mkdir -p /etc/apt/keyrings && \
    curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key | gpg --dearmor -o /etc/apt/keyrings/nodesource.gpg && \
    echo "deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_22.x nodistro main" > /etc/apt/sources.list.d/nodesource.list && \
    apt-get update && \
    apt-get install -y --no-install-recommends nodejs && \
    apt-get purge -y gnupg && \
    apt-get autoremove -y && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies first (cached layer)
COPY packages/redis /app/packages/redis
COPY agentic-ai/viola-agent/pyproject.toml agentic-ai/viola-agent/README.md agentic-ai/viola-agent/LICENSE ./
# Monorepo path deps use ../../packages/redis; inside the image keep redis under /app.
RUN sed -i 's|path = "../../packages/redis", editable = true|path = "packages/redis"|' pyproject.toml && \
    mkdir -p viola bridge && touch viola/__init__.py && \
    uv pip install --system --no-cache . && \
    rm -rf viola bridge

# Copy the full source and install
COPY agentic-ai/viola-agent/viola/ viola/
# Repo-root .dockerignore must exclude bridge/node_modules; npm install below.
COPY agentic-ai/viola-agent/bridge/ bridge/
COPY agentic-ai/viola-agent/main.py agentic-ai/viola-agent/chatbot_audit_ctx.py ./
RUN uv pip install --system --no-cache ".[api,twilio,whatsapp_webhook]"

# MCP packages — monorepo default installs identity-mcp + hr-mcp.
# Optional MCP_PACKAGE is installed *in addition* (external/extra package), not instead of defaults.
# Layout: /opt/mcp/packages/{redis,mcp-common}, /opt/mcp/identity-service, /opt/mcp/hr-service
ARG MCP_PACKAGE=""
COPY packages/mcp-common /opt/mcp/packages/mcp-common
COPY packages/redis /opt/mcp/packages/redis
COPY agentic-ai/mcp/identity-service /opt/mcp/identity-service
COPY agentic-ai/mcp/hr-service /opt/mcp/hr-service
RUN sed -i 's|path = "../redis", editable = true|path = "../redis"|' /opt/mcp/packages/mcp-common/pyproject.toml && \
    for pkg in /opt/mcp/identity-service /opt/mcp/hr-service; do \
      sed -i 's|path = "../../../packages/redis", editable = true|path = "../packages/redis"|' "$pkg/pyproject.toml" && \
      sed -i 's|path = "../../../packages/mcp-common", editable = true|path = "../packages/mcp-common"|' "$pkg/pyproject.toml"; \
    done && \
    uv pip install --system --no-cache /opt/mcp/packages/redis && \
    uv pip install --system --no-cache /opt/mcp/packages/mcp-common && \
    uv pip install --system --no-cache /opt/mcp/identity-service /opt/mcp/hr-service && \
    if [ -n "$MCP_PACKAGE" ]; then \
      uv pip install --system --no-cache "$MCP_PACKAGE"; \
    fi && \
    rm -rf /opt/mcp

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

COPY agentic-ai/viola-agent/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN sed -i 's/\r$//' /usr/local/bin/entrypoint.sh && chmod +x /usr/local/bin/entrypoint.sh

USER viola
ENV HOME=/home/viola

# Gateway default port
EXPOSE 18790

ENTRYPOINT ["entrypoint.sh"]
CMD ["status"]
