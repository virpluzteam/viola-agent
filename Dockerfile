# Build from the repository root:
#   docker build .
#
# Optional extra MCP package, installed with pip:
#   --build-arg MCP_PACKAGE=your-mcp-pkg==1.0.0
# (Phase 6 of PLAN.md replaces this image: no Node bridge, viola serve only.)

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
COPY pyproject.toml README.md LICENSE ./
RUN mkdir -p viola bridge && touch viola/__init__.py && \
    uv pip install --system --no-cache . && \
    rm -rf viola bridge

# Copy the full source and install
COPY viola/ viola/
# .dockerignore must exclude bridge/node_modules; npm install below.
COPY bridge/ bridge/
COPY main.py ./
RUN uv pip install --system --no-cache ".[api,twilio,whatsapp_webhook]"

ARG MCP_PACKAGE=""
RUN if [ -n "$MCP_PACKAGE" ]; then uv pip install --system --no-cache "$MCP_PACKAGE"; fi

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

COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN sed -i 's/\r$//' /usr/local/bin/entrypoint.sh && chmod +x /usr/local/bin/entrypoint.sh

USER viola
ENV HOME=/home/viola

# Gateway default port
EXPOSE 18790

ENTRYPOINT ["entrypoint.sh"]
CMD ["status"]
