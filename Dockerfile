FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    RELATORIO_ESTRESSE_HOST=0.0.0.0

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY Coleta_metricas.py .

EXPOSE 5051/tcp

CMD ["python", "-u", "Coleta_metricas.py"]
