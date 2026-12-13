FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
COPY static ./static
ENV PYTHONUNBUFFERED=1
# One worker: the app keeps open positions in memory and must never run twice at once.
CMD exec gunicorn --workers 1 --threads 8 --timeout 60 --bind :$PORT app:app
