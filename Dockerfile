FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 LEVELPROOF_HOST=0.0.0.0
WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt
COPY core/ core/
COPY agent/ agent/
COPY maps/ maps/
COPY app.py scenarios.py benchmark.py index.html ./
USER 65534:65534
EXPOSE 7860
CMD ["python", "app.py"]
