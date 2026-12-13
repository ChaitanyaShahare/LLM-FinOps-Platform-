FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY pyproject.toml constraints.txt README.md ./
COPY src ./src
# Optional extras, e.g. --build-arg PIP_EXTRAS=aws for AWS KMS tenant keys.
ARG PIP_EXTRAS=""
RUN pip install -c constraints.txt ".${PIP_EXTRAS:+[$PIP_EXTRAS]}"

RUN useradd --system --uid 10001 --home-dir /app finops \
    && mkdir -p /var/lib/llm-finops/raw-parquet \
    && chown finops /var/lib/llm-finops/raw-parquet
USER 10001

EXPOSE 8090
HEALTHCHECK --interval=10s --timeout=3s --retries=5 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/health', timeout=2)"

# Migrations run separately (python -m app.db.migrate) with the admin connection;
# the API itself connects as the non-superuser application role.
CMD ["uvicorn", "--factory", "app.api.main:create_app", "--host", "0.0.0.0", "--port", "8090", "--proxy-headers"]
