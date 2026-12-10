# SPDX-License-Identifier: AGPL-3.0-only
# SPDX-FileCopyrightText: 2024-2025 Univention GmbH

ARG UCS_BASE_IMAGE_TAG=5.2.7-build.20261210@sha256:4795b420a4c8df8ac4c19ab3ef39fd8f96fae96b3e3209a8981aa9ada92eae62
ARG UCS_BASE_IMAGE=gitregistry.knut.univention.de/univention/dev/projects/ucs-base-image/ucs-base

ARG WORKDIR="/app"

FROM ${UCS_BASE_IMAGE}:${UCS_BASE_IMAGE_TAG} as build
ARG WORKDIR
WORKDIR ${WORKDIR}

RUN apt-get -qq update \
  && apt-get --assume-yes --verbose-versions --no-install-recommends install \
  python3-pip \
  libldap2-dev \
  && rm -fr /var/lib/apt/lists/* /var/cache/apt/archives/*

ENV \
  WEB_CONCURRENCY=1 \
  # Do not buffer `stdout`
  PYTHONUNBUFFERED=1 \
  # Do not create `.pyc` files
  PYTHONDONTWRITEBYTECODE=1 \
  # Do not exceed connection pool
  POETRY_INSTALLER_MAX_WORKERS=5 \
  # Do not ask questions
  POETRY_NO_INTERACTION=1 \
  # Put .venv inside source folder
  POETRY_VIRTUALENVS_IN_PROJECT=1 \
  # Cache of poetry
  POETRY_CACHE_DIR=/tmp/poetry_cache

# install Poetry
RUN pip3 install --break-system-packages --no-cache-dir poetry==1.6.1

# copy source code
COPY ./univention ${WORKDIR}/univention/
COPY ./tests ${WORKDIR}/tests/
COPY poetry.lock \
  pyproject.toml \
  ${WORKDIR}/

# install dependencies
RUN poetry install --with dev
