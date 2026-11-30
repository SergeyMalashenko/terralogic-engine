# syntax=docker/dockerfile:1
# terralogic-mcp — головной движок отчётов (:8004). Контекст — корень workspace.
# Внутри образа: движок (uv, extras mcp+pdf+map), WeasyPrint system libs,
# Hermes Agent в изолированном venv (вызывается subprocess'ом из движка),
# профили Hermes writer/critic с base_url на Ollama хоста.
FROM python:3.11-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# WeasyPrint: pango/harfbuzz/gdk-pixbuf + шрифты DejaVu для кириллицы в PDF
RUN apt-get update && apt-get install -y --no-install-recommends \
      libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz0b libharfbuzz-subset0 \
      libfontconfig1 libgdk-pixbuf-2.0-0 shared-mime-info fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY terralogic-engine/ /app/terralogic-engine/
RUN uv sync --directory /app/terralogic-engine --locked --no-dev --no-editable \
      --extra mcp --extra pdf --extra map

# Hermes Agent — изолированный venv (uv sync, как на хосте), чтобы его
# дерево зависимостей не пересекалось с зависимостями движка. Исходники
# вендорены в docker/hermes-agent (wheel/sdist upstream запрещает,
# GitHub codeload отдаёт 429) — commit 18a76be12.
COPY docker/hermes-agent/ /opt/hermes-agent/
RUN uv sync --directory /opt/hermes-agent --locked --no-dev

# Профили Hermes (writer/critic): base_url -> Ollama на хосте.
# Контейнер работает от uid 1000: профили и домашний каталог — доступны на запись.
COPY docker/hermes-profiles/ /opt/hermes-profiles/
RUN chmod -R a+rwX /opt/hermes-profiles \
 && mkdir -p /home/app && chown 1000:1000 /home/app

ENV HOME=/home/app \
    PATH="/opt/hermes-agent/.venv/bin:${PATH}" \
    TERRALOGIC_WRITER_CMD=/app/terralogic-engine/scripts/hermes-writer.sh \
    TERRALOGIC_CRITIC_CMD=/app/terralogic-engine/scripts/hermes-qa.sh \
    TERRALOGIC_WRITER_HOME=/opt/hermes-profiles/writer \
    TERRALOGIC_QA_HOME=/opt/hermes-profiles/critic \
    GEODOCS_HOME=/data/geodocs

EXPOSE 8004
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["/app/terralogic-engine/.venv/bin/python", "-c", "import httpx,sys; sys.exit(0 if httpx.get('http://127.0.0.1:8004/mcp', timeout=4).status_code in (400,405,406) else 1)"]

CMD ["/app/terralogic-engine/.venv/bin/terralogic-mcp", \
     "--transport", "streamable-http", "--host", "0.0.0.0", "--port", "8004", \
     "--sse-response", "--store", "/data/case-store", \
     "--nspd-url", "http://pynspd:8001/mcp", \
     "--osm-url", "http://pyosm:8002/mcp", \
     "--dgis-url", "http://py2gis:8003/mcp", \
     "--rgis-url", "http://pyrgis:8005/mcp", \
     "--geodocs-url", "http://geodocs:8006/mcp"]
