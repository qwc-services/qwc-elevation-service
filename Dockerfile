ARG BASE_TAG=latest
FROM sourcepole/qwc-uwsgi-base:alpine-$BASE_TAG

ARG UPDATE_DEPS=false

WORKDIR /srv/qwc_service

COPY pyproject.toml uv.lock ./

RUN \
    apk add --no-cache --update --virtual runtime-deps py3-gdal && \
    uv venv --system-site-packages && \
    if [ "${UPDATE_DEPS}" = "true" ]; then \
        uv lock --upgrade; \
    fi && \
    uv sync --frozen && \
    uv cache clean

COPY src /srv/qwc_service/
COPY schemas /srv/qwc_service/schemas/

ENV SERVICE_MOUNTPOINT=/elevation
