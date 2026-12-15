# Background traffic for the recommender (standard library only).
#   docker build -t traffic-gen:dev loadtest/traffic_gen/
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY traffic_gen.py .
RUN python -m py_compile traffic_gen.py && useradd --uid 10001 app
USER app
CMD ["python", "traffic_gen.py"]
