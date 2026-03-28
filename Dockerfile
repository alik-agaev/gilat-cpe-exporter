FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY satellite_exporter.py .

ENV SATELLITE_HOST=10.28.202.133
ENV SATELLITE_PORT=80
ENV EXPORTER_PORT=9877
ENV SCRAPE_INTERVAL=15
ENV LOG_LEVEL=INFO

EXPOSE 9877

CMD ["python", "satellite_exporter.py"]
