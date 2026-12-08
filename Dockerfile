FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg git curl ca-certificates xz-utils \
    && rm -rf /var/lib/apt/lists/*

# Node.js 22 for the PO token provider
RUN curl -fsSL https://nodejs.org/dist/v22.14.0/node-v22.14.0-linux-x64.tar.xz -o /tmp/node.tar.xz \
    && tar -xJf /tmp/node.tar.xz -C /usr/local --strip-components=1 \
    && rm /tmp/node.tar.xz

# BgUtils POT provider HTTP server (helps with YouTube bot checks on server IPs)
RUN git clone --single-branch --branch 2.0.2 --depth 1 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /pot \
    && cd /pot/server && npm ci --omit=dev && npx tsc

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt bgutil-ytdlp-pot-provider

COPY app/ ./

EXPOSE 7860
CMD node /pot/server/build/main.js & exec uvicorn main:app --host 0.0.0.0 --port ${PORT:-7860}
