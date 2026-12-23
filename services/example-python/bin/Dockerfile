# Контекст сборки — корень репозитория.
FROM python:3.11-slim
COPY sdk/python /sdk
COPY services/example-python/bin /app
WORKDIR /app
RUN pip install --no-cache-dir /sdk -r requirements.txt
USER nobody
EXPOSE 8081
CMD ["python", "main.py"]
