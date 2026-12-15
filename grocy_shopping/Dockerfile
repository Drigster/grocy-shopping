FROM alpine:3.23
RUN apk add --no-cache python3 py3-numpy py3-pillow poppler-utils tzdata
COPY app /app
ENV HOME=/data PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
CMD ["python3", "/app/server.py"]
