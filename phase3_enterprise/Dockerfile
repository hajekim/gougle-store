FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080

WORKDIR /app

COPY pyproject.toml README.md ./
COPY phase1_data ./phase1_data
COPY phase2_agent ./phase2_agent
COPY phase3_enterprise ./phase3_enterprise
COPY okf_bundle ./okf_bundle

ARG INCLUDE_LOCAL_FIXTURES=0

RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin appuser \
    && mkdir -p /var/lib/guoglestore \
    && pip install --no-cache-dir --upgrade pip setuptools wheel \
    && pip install --no-cache-dir --no-deps . \
    && pip install --no-cache-dir \
        "langchain==1.7.1" \
        "langgraph==1.3.5" \
        "langgraph-checkpoint-sqlite==3.2.0" \
        "langgraph-checkpoint-postgres==3.3.0" \
        "psycopg[binary,pool]==3.3.4" \
        "langchain-google-genai==4.6.1" \
        "google-genai==3.12.0" \
        "google-cloud-bigquery==3.47.2" \
        "google-cloud-storage==3.18.2" \
        "google-cloud-spanner==3.72.3" \
        "a2a-sdk==1.4.1" \
        "pydantic==2.14.4" \
        "networkx==3.7" \
        "cryptography==51.0.1" \
        "pyyaml==6.0.5" \
        "httpx==0.29.0" \
        "uvicorn==0.58.0" \
    && if [ "${INCLUDE_LOCAL_FIXTURES}" = "1" ]; then \
        python -m phase1_data.generate_data \
        && python -m phase1_data.validate_okf okf_bundle --require-all-tiers --manifest-out generated/okf_manifest.json; \
       fi \
    && chown -R root:root /app \
    && chmod -R a+rX,go-w /app \
    && chown -R appuser:appuser /var/lib/guoglestore

USER appuser

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8080\")}/healthz', timeout=3)"

CMD ["sh", "-c", "exec uvicorn phase3_enterprise.a2a_server:create_a2a_asgi_app --factory --host 0.0.0.0 --port ${PORT:-8080}"]
