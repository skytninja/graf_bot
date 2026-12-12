FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 bot \
    && useradd --uid 10001 --gid bot --no-create-home bot \
    && install -d -m 0700 -o bot -g bot /app/data

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py packet.py illustration.py ./
COPY cards/ ./cards/

USER bot
CMD ["python", "bot.py"]
