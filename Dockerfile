FROM python:3.13-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends fonts-liberation fonts-dejavu-core fonts-noto-core \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY pdftranslate pdftranslate
RUN pip install --no-cache-dir ".[web]" && useradd --uid 10001 --create-home app \
 && mkdir /data && chown app /data
USER app
WORKDIR /home/app
ENV XDG_DATA_HOME=/data/share XDG_CONFIG_HOME=/data/config XDG_CACHE_HOME=/data/cache PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8000
HEALTHCHECK --start-period=20s CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/health', timeout=5)"]
CMD ["pdftranslate", "web", "--host", "0.0.0.0"]
