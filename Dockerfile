# One image for both services; docker-compose.yml picks the command.
FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY server.py mcp_auth.py ./
COPY data_api/ data_api/

# Run as an unprivileged user. Settings come from the environment at run time;
# no .env is copied into the image (see .dockerignore).
RUN useradd --system --uid 10001 --no-create-home app
USER app

EXPOSE 8000 8765
CMD ["python", "server.py"]
