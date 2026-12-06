FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY warthog_stats.py .
USER 10001:10001

CMD ["python", "warthog_stats.py"]
