FROM python:3.12.8-slim-bookworm
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
COPY requirements.txt .
RUN pip install -r requirements.txt && pip freeze > /app/requirements.lock
COPY . .
ARG GIT_SHA=unknown
ENV GIT_SHA=${GIT_SHA}
