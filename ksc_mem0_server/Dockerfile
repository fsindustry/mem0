# ---- Stage 1: 前端构建(Vite + React + Antd) ----
FROM node:20-slim AS frontend
WORKDIR /dashboard
COPY ksc_mem0_server/dashboard/package.json ksc_mem0_server/dashboard/package-lock.json* ./
RUN npm ci || npm install
COPY ksc_mem0_server/dashboard/ ./
# vite build 产物输出到 ../static(相对 dashboard/,即 /static)
RUN npm run build

# ---- Stage 2: Python 运行时 ----
FROM python:3.12-slim

WORKDIR /app

# psycopg/sqlalchemy 等大多有 wheel;保留 build-essential 以防个别包需编译
RUN apt-get update && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*

# mem0 官方 SDK(本仓库 ./mem0,editable 安装,保留最新底座)
COPY pyproject.toml README.md LICENSE ./
COPY mem0/ ./mem0/
RUN pip install --no-cache-dir -e ./mem0

# 本服务
COPY ksc_mem0_server/ ./ksc_mem0_server/
# 前端构建产物(Stage 1 生成),由 FastAPI catch-all 托管
COPY --from=frontend /static ./ksc_mem0_server/static/
RUN pip install --no-cache-dir -r ksc_mem0_server/requirements.txt

ENV PYTHONPATH=/app
EXPOSE 8000

CMD ["python", "-m", "ksc_mem0_server"]
