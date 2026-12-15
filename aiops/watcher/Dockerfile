# Watcher image. Build context is aiops/ (so common/ can be copied in):
#   docker build -f aiops/watcher/Dockerfile --target test aiops/      # run its tests
#   docker build -f aiops/watcher/Dockerfile -t watcher:dev aiops/      # shipped image
#
# policy.yaml is part of watcher/, so the test stage validates the exact policy
# that ships: a broken policy fails the build.

FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
WORKDIR /app
COPY watcher/requirements.txt .
RUN pip install -r requirements.txt
COPY common/ common/
COPY watcher/ watcher/

# ----------------------------------------------------------------- test stage
FROM base AS test
COPY tests/requirements.txt tests-requirements.txt
RUN pip install -r tests-requirements.txt
COPY tests/ tests/
RUN python -m pytest -q tests/test_watcher.py

# -------------------------------------------------------------- runtime stage
FROM base AS runtime
RUN useradd --create-home --uid 10001 app
ENV SERVICE_NAME=watcher
USER app
EXPOSE 8080
CMD ["uvicorn", "watcher.main:app", "--host", "0.0.0.0", "--port", "8080", "--no-access-log", "--log-level", "warning"]
