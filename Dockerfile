FROM python:3.13-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --only-binary=:all: -r requirements.txt \
    && adduser -D -H -u 10001 preview \
    && install -d -o preview -g preview /app/.preview-cache
COPY server.py game.py preview-data.json ./

USER preview
EXPOSE 4173
CMD ["python", "server.py"]
