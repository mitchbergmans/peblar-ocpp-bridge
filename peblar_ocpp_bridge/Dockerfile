FROM python:3.13-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY peblar_bridge ./peblar_bridge

CMD ["python", "-m", "peblar_bridge"]
