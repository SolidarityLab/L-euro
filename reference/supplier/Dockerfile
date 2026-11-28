# SPDX-License-Identifier: EUPL-1.2
# Build from the repository root:
#   docker build -f reference/supplier/Dockerfile .
FROM python:3.13-slim
RUN useradd --system --uid 10002 supplier
WORKDIR /srv
COPY reference/supplier/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY reference/supplier/supplier_app/ /srv/supplier_app/
ENV PYTHONUNBUFFERED=1
USER supplier
EXPOSE 8100
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8100/supplier/api/health')"
CMD ["uvicorn", "supplier_app.main:app", "--host", "0.0.0.0", "--port", "8100", "--proxy-headers", "--forwarded-allow-ips", "*"]
