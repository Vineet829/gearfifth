FROM python:3.13-slim@sha256:7c61056e61ac89e852de05f3dc6fa51a6dd2181797bceed46aa725dd7cb2cd3b
RUN apt-get update && apt-get install -y --no-install-recommends bubblewrap ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir pytest==9.1.1 pytest-asyncio==1.4.0 httpx==0.28.1 \
    pathspec==1.1.1 prompt-toolkit==3.0.53 regex==2026.9.10 \
    && useradd -m -u 1000 gearfifth
USER gearfifth
WORKDIR /tmp
