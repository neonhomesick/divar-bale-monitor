FROM python:3.12-slim

ARG HTTP_PROXY=""
ARG HTTPS_PROXY=""
ARG http_proxy=""
ARG https_proxy=""

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py dashboard.py analyze.py ./

HEALTHCHECK --interval=60s --timeout=5s --start-period=10m --retries=2 \
  CMD test -n "$(find /tmp/ok -mmin -10 2>/dev/null)"

CMD ["python", "app.py"]
