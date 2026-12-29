FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY hp7cloud hp7cloud
CMD ["python", "-m", "hp7cloud", "/data/config.json"]
