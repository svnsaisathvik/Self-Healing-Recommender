# Recommender image, built in three stages:
#   train   - trains the item-kNN model from the MovieLens CSVs
#   test    - runs pytest; `docker build --target test .` fails if any test fails
#   runtime - slim image with only the app code and the trained model (shipped)

# ---------------------------------------------------------------- train stage
FROM python:3.12-slim AS train
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /src
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY config.py model.py train.py ./
COPY data/ data/
RUN python train.py

# ----------------------------------------------------------------- test stage
FROM train AS test
COPY requirements-dev.txt .
RUN pip install -r requirements-dev.txt
COPY . .
RUN python -m pytest

# -------------------------------------------------------------- runtime stage
FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
# One maths thread per process. NumPy's BLAS otherwise starts a thread per host
# core; under the pod's 0.5-CPU limit they exhaust the CFS quota and the pod is
# throttled for the rest of each 100 ms period: 68 ms per /recommend instead of 3 ms.
ENV OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt \
 && useradd --create-home --uid 10001 app

COPY config.py faults.py logging_json.py main.py model.py faults.json ./
COPY templates/ templates/
COPY --from=train /src/artifacts/model.npz artifacts/model.npz

# Build identity, passed in by Jenkins: docker build --build-arg APP_VERSION=build-23 ...
ARG APP_VERSION=dev
ARG GIT_COMMIT=unknown
ENV APP_VERSION=${APP_VERSION} GIT_COMMIT=${GIT_COMMIT} TRACK=stable

USER app
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/ready', timeout=2).status == 200 else 1)"

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--log-level", "warning"]
