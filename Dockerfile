FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
COPY requirements/py312.txt ./requirements/
RUN python -m pip install -r requirements.txt -c requirements/py312.txt \
    && python -m pip check

COPY docker/entrypoint.py ./docker/
COPY src/ ./src/
RUN mkdir -p /app/logs /app/temp /app/repos /app/data /app/reports

EXPOSE 9292

ENTRYPOINT ["python", "/app/docker/entrypoint.py"]
