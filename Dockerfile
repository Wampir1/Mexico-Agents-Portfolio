FROM node:24.19.0-bookworm-slim AS frontend
WORKDIR /build
COPY frontend/package*.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY backend/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt && useradd --uid 10001 --create-home app
COPY backend/ ./backend/
COPY config/ ./config/
COPY prompts/article.en.txt ./prompts/article.en.txt
COPY prompts/blog.ru.txt ./prompts/blog.ru.txt
COPY prompts/ya.ru.txt ./prompts/ya.ru.txt
COPY prompts/news.ru.txt ./prompts/news.ru.txt
COPY prompts/other.ru.txt ./prompts/other.ru.txt
COPY private/blog/ ./private/blog/
COPY private/ya/ ./private/ya/
COPY private/news/ ./private/news/
COPY private/other/ ./private/other/
COPY portfolio/blog/ ./portfolio/blog/
COPY portfolio/ya/ ./portfolio/ya/
COPY portfolio/news/ ./portfolio/news/
COPY portfolio/other/ ./portfolio/other/
COPY portfolio/portfolio-assets/ ./portfolio/portfolio-assets/
COPY demo/ ./demo/
COPY tests/ ./tests/
COPY --from=frontend /build/dist ./frontend/dist
USER app
EXPOSE 8000
CMD ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--no-proxy-headers"]
