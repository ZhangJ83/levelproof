ARG LEVELPROOF_PYTHON_IMAGE=python:3.12-slim
FROM ${LEVELPROOF_PYTHON_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 LEVELPROOF_HOST=0.0.0.0 LEVELPROOF_PORT=7860
WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt
COPY core/ core/
COPY agent/ agent/
COPY maps/ maps/
COPY eval/ eval/
COPY app/ app/
COPY app.py scenarios.py benchmark.py live_smoke.py demo.py ./
RUN install -d -m 0700 -o 65534 -g 65534 /var/lib/levelproof
USER 65534:65534
EXPOSE 7860
CMD ["python", "app.py"]
