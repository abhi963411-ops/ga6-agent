FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HEADLESS=true \
    PORT=8080

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl ca-certificates git libatomic1 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app

COPY pyproject.toml uv.lock .python-version README.md ./
COPY src/ ./src/
RUN uv sync --frozen --no-dev
RUN uv run playwright install --with-deps chromium

COPY agent.py ./

RUN mkdir -p /app/workspace /app/browser_profile

EXPOSE 8080

CMD ["uv", "run", "--no-sync", "python", "agent.py"]
