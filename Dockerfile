FROM python:3.15-slim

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
RUN groupadd --gid 10001 autocure \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin autocure \
    && mkdir -p /app/logs /app/temp /app/repos /app/data /app/reports \
    && chown -R autocure:autocure /app

USER 10001:10001

EXPOSE 9292

ENTRYPOINT ["python", "/app/docker/entrypoint.py"]
