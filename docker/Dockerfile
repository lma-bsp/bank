FROM python:3.12-slim
WORKDIR /srv
RUN useradd --system --uid 10001 --no-create-home bank
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app app
COPY migrations migrations
USER bank
EXPOSE 8210
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8210", "--workers", "2", \
     "--proxy-headers", "--forwarded-allow-ips", "127.0.0.1"]
