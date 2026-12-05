FROM python:3.12-slim
WORKDIR /app
COPY worker/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY adapters ./adapters
COPY worker ./worker
USER nobody
CMD ["uvicorn", "worker.app:app", "--host", "0.0.0.0", "--port", "8000"]
