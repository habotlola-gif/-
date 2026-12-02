# Для любого хостинга с Docker. Задайте BOT_TOKEN, TG_API_ID, TG_API_HASH, SESSION_KEY
# и WEBHOOK_URL (публичный https-адрес сервиса) — или не задавайте WEBHOOK_URL, тогда бот сам опрашивает Telegram.
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY news_bot ./news_bot
ENV PYTHONUNBUFFERED=1
CMD ["python", "-m", "news_bot"]
