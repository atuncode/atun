# atun API server image: the authenticated MCP/HTTP front of atun (atun serve --http). It carries NO model: Ollama runs in its own container.
# Build from the repository root:  docker build -f server/Dockerfile -t atun-server:local .
# syntax=docker/dockerfile:1.7
FROM python:3.14-slim AS wheels
WORKDIR /src
COPY pyproject.toml README.md ./
COPY atun ./atun
RUN pip wheel --no-cache-dir --wheel-dir /wheels ".[docs]"        # docs: matplotlib, pillow, reportlab, pymupdf: scripts the agent writes need them and the container cannot pip install at run time

FROM python:3.14-slim
# bash/git: the agent's shell and git tools; util-linux: `unshare`; tini: clean signal handling / zombie reaping
# documents: libcairo2 (charts and icons inside .docx), pandoc (odt/epub/rtf/pptx), libreoffice-writer (designed .pdf without a browser), poppler-utils (read PDFs), graphviz (diagrams), fonts
RUN apt-get update \
 && apt-get install -y --no-install-recommends bash git tini ca-certificates util-linux \
      libcairo2 pandoc libreoffice-writer poppler-utils graphviz fonts-dejavu-core fonts-liberation \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 10001 --home-dir /home/atun --shell /usr/sbin/nologin atun \
 && mkdir -p /config /state /workspace /home/atun /atun-home \
 && chown 10001:10001 /config /state /workspace /home/atun /atun-home && chmod 700 /config /state /atun-home
COPY --from=wheels /wheels /wheels
RUN pip install --no-cache-dir --no-index --find-links=/wheels "atun[docs]" && rm -rf /wheels
ENV HOME=/home/atun \
    PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    ATUN_CONFIG_DIR=/config ATUN_STATE_DIR=/state ATUN_REMOTE_ROOT=/workspace ATUN_HOME=/atun-home \
    ATUN_PROVIDER=ollama OLLAMA_BASE_URL=http://ollama:11434 \
    ATUN_REMOTE_EXEC=0
USER 10001
WORKDIR /workspace
EXPOSE 8765
HEALTHCHECK --interval=15s --timeout=4s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8765/healthz', timeout=3).read()==b'ok' else 1)"
ENTRYPOINT ["tini", "--"]
CMD ["atun", "serve", "--http", "--host", "0.0.0.0", "--port", "8765"]
