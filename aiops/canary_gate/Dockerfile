# Canary gate image. Build context is aiops/ (so common/ can be copied in):
#   docker build -f aiops/canary_gate/Dockerfile --target test aiops/      # run its tests
#   docker build -f aiops/canary_gate/Dockerfile -t canary-gate:dev aiops/  # shipped image

FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
WORKDIR /app
COPY canary_gate/requirements.txt .
RUN pip install -r requirements.txt
COPY common/ common/
COPY canary_gate/ canary_gate/

# ----------------------------------------------------------------- test stage
FROM base AS test
COPY tests/requirements.txt tests-requirements.txt
RUN pip install -r tests-requirements.txt
COPY tests/ tests/
RUN python -m pytest -q tests/test_canary_gate.py

# -------------------------------------------------------------- runtime stage
FROM base AS runtime
RUN useradd --create-home --uid 10001 app
ENV SERVICE_NAME=canary-gate
USER app
EXPOSE 8080
CMD ["uvicorn", "canary_gate.main:app", "--host", "0.0.0.0", "--port", "8080", "--no-access-log", "--log-level", "warning"]
