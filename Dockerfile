FROM denoland/deno:bin AS deno

FROM python:3.12-slim
# deno: yt-dlp braucht für YouTube eine JavaScript-Laufzeit
COPY --from=deno /deno /usr/local/bin/deno
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -m -u 1000 app && mkdir -p /app /state /media/livesets \
    && chown app:app /app /state /media/livesets
USER app
# venv gehört app, damit yt-dlp sich vor jedem Lauf aktualisieren kann
RUN python -m venv /home/app/venv
ENV PATH=/home/app/venv/bin:$PATH PYTHONUNBUFFERED=1 \
    LIVESET_OUTPUT_DIR=/media/livesets LIVESET_STATE_DIR=/state LIVESET_TMP_DIR=/media/livesets/.tmp \
    LIVESET_AUTO_UPDATE=1 LIVESET_HOST=0.0.0.0
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
EXPOSE 8095
CMD ["python", "web.py"]
