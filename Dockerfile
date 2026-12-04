FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY requirements-knowledge.txt .
RUN pip install --no-cache-dir -r requirements-knowledge.txt
COPY stayops stayops
COPY alembic.ini .
COPY migrations migrations
COPY stage-0/demo-data.yaml stage-0/demo-data.yaml
COPY stage-0/demo-sla.json stage-0/demo-sla.json
RUN install -d -o 10001 -g 10001 /var/lib/stayops-external /var/lib/stayops-pms
USER 10001:10001

