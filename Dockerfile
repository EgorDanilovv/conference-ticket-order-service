FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV PYTHONUNBUFFERED=1 DB_PATH=/data/ticket_order.db
VOLUME /data
EXPOSE 8000
# один процесс с потоками: встроенный воркер (outbox, сроки, возвраты) запускается вместе с API
CMD ["gunicorn", "-w", "1", "--threads", "32", "--backlog", "2048", "--timeout", "60", "-b", "0.0.0.0:8000", "ticket_order.wsgi:app"]
