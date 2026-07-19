FROM node:22-alpine AS ui-builder
WORKDIR /ui
COPY frontend/package*.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.11-slim
WORKDIR /app
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 curl \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
COPY --from=ui-builder /ui/dist /app/frontend/dist
ENV PYTHONUNBUFFERED=1 PYTHONPATH=/app/src
CMD ["uvicorn", "workflow_api:app", "--host", "0.0.0.0", "--port", "8001"]
