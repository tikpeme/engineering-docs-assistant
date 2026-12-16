# Ingest worker
# Build:  docker build -t docs-ingest services/ingest
# Run:    see the README; needs AWS credentials and DOCS_BUCKET / DB_* settings

FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Apply Debian security fixes newer than the base image (reduces ECR scan findings)
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*

# CA bundle so the IAM-auth database connection can verify Aurora's TLS certificate
ADD --chmod=644 https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem /app/rds-ca.pem

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# --chmod: files must be readable by the non-root "app" user, whatever mode they have on the host
COPY --chmod=644 *.py ./

RUN useradd --create-home --uid 1000 app
USER app

# No port: the worker serves nothing. It pulls work, processes it and exits.
CMD ["python", "worker.py"]
