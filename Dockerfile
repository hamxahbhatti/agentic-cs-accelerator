FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

COPY assistant.yaml ./

# Run as an unprivileged user
RUN useradd --create-home --uid 10001 app
USER app

# Each MCP server overrides this command in docker-compose.yml
CMD ["uvicorn", "--factory", "csa.telco_mcp.server:app", "--host", "0.0.0.0", "--port", "8001"]
