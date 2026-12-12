FROM python:3.10-slim

# Slim image: no PyTorch / transformers (the heavy Laya stack is removed from
# the SaaS runtime). psycopg, pgvector, numpy and cryptography all ship binary
# wheels, so no compiler toolchain is needed.
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

# One worker process keeps exactly one background job-queue worker running;
# --threads lets it serve concurrent HTTP requests on the 8 GB homeserver.
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "1", "--threads", "8", "--timeout", "300", "app:app"]
