FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt ./
RUN pip install -r requirements.txt
COPY app.py index.html fonts.css nazzel.apk ./
COPY fonts ./fonts

ENV PORT=7860
EXPOSE 7860
CMD ["sh","-c","exec gunicorn -w 1 -k gthread --threads 16 -t 600 -b 0.0.0.0:${PORT} app:app"]
