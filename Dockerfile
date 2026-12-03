FROM python:3.15-slim

# Inside a container the server must listen on the container's network. Publish the port on the
# host's loopback only (-p 127.0.0.1:8765:8765) and put an HTTPS reverse proxy in front.
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    OBSIDIAN_MEMORY_VAULT=/vault \
    OBSIDIAN_MEMORY_STATE_DIR=/state \
    OBSIDIAN_MEMORY_HOST=0.0.0.0 \
    OBSIDIAN_MEMORY_ALLOW_NON_LOOPBACK_LISTEN=true \
    OBSIDIAN_MEMORY_PORT=8765

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install . && mkdir -p /vault /state

# Run as the vault owner's uid:gid (set in compose.yaml), never as root.
USER 1000:1000
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/healthz', timeout=3)"
ENTRYPOINT ["obsidian-memory-mcp"]
CMD ["serve"]
