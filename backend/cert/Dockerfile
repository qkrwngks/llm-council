# Sandbox for model-written certification programs (interval arithmetic).
# Runs with no network, read-only root and an unprivileged user (see cert_runner.py).
FROM python:3.12-slim
RUN pip install --no-cache-dir python-flint==0.7.1 mpmath==1.3.0 numpy==2.1.3
WORKDIR /tmp
