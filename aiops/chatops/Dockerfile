# ChatOps image. Build context is aiops/ (so common/ can be copied in):
#   docker build -f aiops/chatops/Dockerfile --target test aiops/      # run its tests
#   docker build -f aiops/chatops/Dockerfile -t chatops:dev aiops/      # shipped image
#
# No LLM SDK: Groq's API is plain HTTPS + JSON (chatops/groq.py). GROQ_API_KEY
# comes from a Kubernetes Secret at run time, never from this image.

FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY chatops/requirements.txt .
RUN pip install -r requirements.txt
COPY common/ common/
COPY chatops/ chatops/

# ----------------------------------------------------------------- test stage
FROM base AS test
COPY tests/requirements.txt tests-requirements.txt
RUN pip install -r tests-requirements.txt
COPY tests/ tests/
RUN python -m pytest -q tests/test_chatops.py

# -------------------------------------------------------------- runtime stage
FROM base AS runtime
RUN useradd --create-home --uid 10001 app
ENV SERVICE_NAME=chatops
USER app
EXPOSE 8080
CMD ["uvicorn", "chatops.main:app", "--host", "0.0.0.0", "--port", "8080", "--no-access-log", "--log-level", "warning"]
