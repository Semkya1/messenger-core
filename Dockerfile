FROM python:3.13-slim
RUN useradd --create-home --uid 10001 messenger && mkdir /data && chown messenger /data
WORKDIR /app
COPY server.py manage.py ./
COPY core core
COPY plugins plugins
COPY static static
USER messenger
ENV HOST=0.0.0.0 PORT=8000 DATA_DIR=/data TRUST_PROXY=1 PYTHONDONTWRITEBYTECODE=1
VOLUME /data
EXPOSE 8000
CMD ["python", "server.py"]
