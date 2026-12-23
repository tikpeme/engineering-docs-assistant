# FastAPI query service
# Build:  docker build -t docs-api services/api
# Run:    see the README; needs AWS credentials and the DB_* / BEDROCK_MODEL_ID settings

# Small official Python image. "slim" = Debian without compilers or docs (~50 MB vs ~400 MB).
FROM python:3.13-slim

# Don't write .pyc files; print logs immediately (no buffering) so CloudWatch gets them live.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Apply Debian security fixes newer than the base image (reduces ECR scan findings)
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*

# CA bundle so the IAM-auth database connection can verify Aurora's TLS certificate
ADD --chmod=644 https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem /app/rds-ca.pem

# Dependencies first, code second. Docker caches each step: when only your .py files
# change, the slow pip install step is reused and a rebuild takes seconds.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# --chmod: files must be readable by the non-root "app" user, whatever mode they have on the host
COPY --chmod=644 *.py demo.html ./

# Never run as root inside the container: if the app were ever compromised,
# the attacker would not have root in the container.
RUN useradd --create-home --uid 1000 app
USER app

EXPOSE 8000

# --host 0.0.0.0: listen on the container's network interface, not just localhost,
# or the ALB (and your Mac) could not reach it.
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
