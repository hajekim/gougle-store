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

RUN pip install --no-cache-dir --upgrade pip setuptools wheel \
    && pip install --no-cache-dir --no-deps . \
    && pip install --no-cache-dir \
        "langchain==1.7.1" \
        "langgraph==1.3.5" \
        "langchain-google-genai==4.6.1" \
        "google-genai==3.12.0" \
        "google-cloud-bigquery==3.47.2" \
        "google-cloud-storage==3.18.2" \
        "google-cloud-spanner==3.72.3" \
        "a2a-sdk==1.4.1" \
        "pydantic==2.14.4" \
        "networkx==3.7" \
        "pyyaml>=6.0.2" \
        "httpx>=0.28.0" \
        "uvicorn>=0.34.0" \
    && python -m phase1_data.generate_data \
    && python -m phase1_data.validate_okf okf_bundle --require-all-tiers --manifest-out generated/okf_manifest.json

EXPOSE 8080

CMD ["sh", "-c", "uvicorn phase3_enterprise.a2a_server:create_a2a_asgi_app --factory --host 0.0.0.0 --port ${PORT:-8080}"]
