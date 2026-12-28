FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py assistant.py stocks.py probe.py autopilot.py stockbot.py alerts.py results.py ./
COPY tools/research.py tools/stock_research.py ./tools/
COPY static ./static
ENV PYTHONUNBUFFERED=1
# One worker: the app keeps open positions in memory and must never run twice at once.
CMD exec gunicorn --workers 1 --threads 8 --timeout 300 --bind :$PORT app:app
