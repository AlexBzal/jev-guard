FROM python:3.11-slim

# Variables de entorno para optimización de Python en contenedores
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Instalar dependencias primero para aprovechar el caché de capas de Docker
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copiar el código fuente de la aplicación, configuración y UI
COPY guard/ ./guard/
COPY config/ ./config/
COPY profiles/ ./profiles/
COPY ui/ ./ui/

# Crear usuario no privilegiado y directorio de datos persistente
RUN useradd --create-home --home-dir /home/appuser --shell /bin/bash appuser && \
    mkdir -p /app/data/runtime && \
    chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

# Verificación de salud integrada sin requerir paquetes externos (curl)
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health')" || exit 1

CMD ["uvicorn", "guard.api:app", "--host", "0.0.0.0", "--port", "8000"]
