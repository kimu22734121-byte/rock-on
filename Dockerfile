# 録音まとめサーバー（rock-on）
# Node.js は公式の node イメージから取り出す（Claude Code を動かすため。apt は使わない）
FROM node:22-slim AS node

FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

# Claude Code（claude -p で要約する。定額プランの範囲内で、API 料金なし）
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && npm install -g @anthropic-ai/claude-code \
    && npm cache clean --force
# ログイン情報は /storage/claude（= D:\server\rock-on\claude）に保存するので、作り直しても消えない
ENV CLAUDE_CONFIG_DIR=/storage/claude \
    DISABLE_AUTOUPDATER=1

WORKDIR /srv/rock-on
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY app ./app
COPY static ./static
COPY docs ./docs

# 録音・要約・文字起こしモデルは /storage に保存（docker-compose.yml で D:\server\rock-on をつなぐ）
ENV STORAGE_DIR=/storage PORT=8000
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
