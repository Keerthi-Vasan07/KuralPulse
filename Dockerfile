FROM python:3.12-slim
WORKDIR /app
COPY . /app
ENV KURAL_HOST=0.0.0.0 KURAL_PORT=8080 KURAL_DATA_DIR=/data PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8080
HEALTHCHECK CMD python -c "import urllib.request,sys;urllib.request.urlopen('http://127.0.0.1:8080/api/health',timeout=3)" || exit 1
CMD ["python", "-m", "kuralpulse", "serve"]
