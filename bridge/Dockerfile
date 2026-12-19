FROM python:3.12-slim
RUN pip install --no-cache-dir "paho-mqtt>=2,<3"
WORKDIR /app
COPY bridge.py schedule.py ./
COPY templates/ ./templates/
ENV STATE_DIR=/data PYTHONUNBUFFERED=1
CMD ["python3", "bridge.py"]
