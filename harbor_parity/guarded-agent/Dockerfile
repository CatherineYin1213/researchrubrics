FROM python:3.12-slim

ARG CODEX_VERSION=0.118.0
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl ca-certificates bash nodejs npm ripgrep git poppler-utils iptables \
    && rm -rf /var/lib/apt/lists/*
RUN npm install -g @openai/codex@${CODEX_VERSION} \
    && pip install --no-cache-dir ddgs==9.16.1 beautifulsoup4==4.14.3
COPY web.py /opt/research-web
COPY research_client.py /usr/local/bin/web
RUN chmod +x /usr/local/bin/web /opt/research-web
COPY AGENTS.md /app/AGENTS.md
