FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY requirements.txt constraints.txt ./
RUN pip install -r requirements.txt -c constraints.txt

COPY edge_plugin ./edge_plugin

# Run as an unprivileged user; the spool directory is the only writable path.
RUN useradd --system --uid 10001 --home-dir /app edgeguard \
    && mkdir -p /var/spool/llm-finops \
    && chown edgeguard /var/spool/llm-finops
USER 10001

EXPOSE 8081
HEALTHCHECK --interval=10s --timeout=3s --retries=5 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8081/health', timeout=2)"

CMD ["uvicorn", "edge_plugin.main:app", "--host", "0.0.0.0", "--port", "8081"]
