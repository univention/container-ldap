# SPDX-License-Identifier: AGPL-3.0-only
# SPDX-FileCopyrightText: 2023-2025 Univention GmbH

###############################################################################
# Dockerfile for the univention-directory-notifier

ARG UCS_BASE_IMAGE_TAG=5.2.7-build.20261203@sha256:a6d1a0de243c8c134d85fd84b0ecec3cef3d02269e3472079fbc6a2b0a3621c8
ARG UCS_BASE_IMAGE=gitregistry.knut.univention.de/univention/dev/projects/ucs-base-image/ucs-base

FROM ${UCS_BASE_IMAGE}:${UCS_BASE_IMAGE_TAG} AS build

SHELL ["/bin/bash", "-euo", "pipefail", "-c"]

###############################################################################
# The following scripts get called during dpkg-install but are not required
# in a container environment
COPY fake.sh /usr/local/bin/call_joinscript
COPY fake.sh /usr/local/bin/create_logfile
COPY fake.sh /usr/local/bin/ucr
COPY fake.sh /usr/local/bin/systemctl
COPY fake.sh /usr/local/bin/univention-config-registry

RUN \
  mkdir /usr/share/univention-lib/ && \
  # The original file would source many bash-helper-functions not required here.
  touch /usr/share/univention-lib/all.sh


###############################################################################
# Final image

FROM ${UCS_BASE_IMAGE}:${UCS_BASE_IMAGE_TAG} AS final

ARG LABEL_CREATED=undefined
ARG LABEL_REVISION=undefined
ARG LABEL_SOURCE=undefined
ARG LABEL_VERSION=undefined

SHELL ["/bin/bash", "-euo", "pipefail", "-c"]

WORKDIR /apt

RUN \
  --mount=type=bind,from=build,source=/usr/local/bin,target=/usr/local/bin \
  --mount=type=bind,from=build,source=/usr/share/univention-lib,target=/usr/share/univention-lib \
  DEBIAN_FRONTEND=noninteractive \
  apt-get --assume-yes --verbose-versions --no-install-recommends install \
  python3 \
  python3-ldap \
  python3-lazy-object-proxy \
  python3-six \
  python3-univention-debhelper \
  # dependencies of univention-directory-notifier
  libldap-2.5-0 \
  libunivention-config0 \
  libunivention-debug1 \
  && \
  chown _apt . && \
  # their dependencies would pull in a full UCS
  apt-get download \
  python3-univention-config-registry \
  univention-directory-notifier \
  && \
  dpkg --install --force-depends ./*.deb && \
  rm ./*.deb && \
  # the postinst creates these empty files, but /var/lib/univention-ldap is a volume
  rm -f \
  /var/lib/univention-ldap/notify/transaction \
  /var/lib/univention-ldap/notify/transaction.lock \
  /var/lib/univention-ldap/schema/id/id \
  /var/lib/univention-ldap/schema/md5 && \
  dpkg-query -f '${Version}' -W univention-directory-notifier > /version

WORKDIR /

# TODO: remove log-dir, when log-to-stdout has been released
#   https://forge.univention.org/bugzilla/show_bug.cgi?id=52716
RUN \
  # Needed to help Python find the config_registry module in there.
  touch /usr/lib/python3/dist-packages/univention/__init__.py && \
  # Needed because the notifier creates its log-file in there.
  mkdir -p /var/log/univention/ && \
  ln --symbolic \
  /dev/stdout \
  /var/log/univention/notifier.log && \
  # univention-translog tries to create /etc/univention/base-forced.conf
  mkdir -p /etc/univention/ && \
  # univention-translong tries to open this file somewhere
  # TRANSFILE ( ALL ) : E: failed to open /var/lib/univention-ldap/schema/id
  mkdir -p /var/lib/univention-ldap-local/schema/id/ && \
  echo '1' > /var/lib/univention-ldap-local/schema/id/id && \
  # Create config files so univention tooling does not try to write them.
  touch /etc/univention/base-defaults.conf \
  /etc/univention/base-forced.conf \
  /etc/univention/base-ldap.conf \
  /etc/univention/base-schedule.conf \
  /etc/univention/base.conf


COPY entrypoint.sh /entrypoint.d/50-entrypoint.sh
COPY run-notifier.sh /

CMD [ \
  "/run-notifier.sh", \
  "-d 4", \
  "-v 3", \
  "-F" \
  ]

LABEL org.opencontainers.image.created="${LABEL_CREATED}"
LABEL org.opencontainers.image.description="Univention LDAP Notifier"
LABEL org.opencontainers.image.licenses="AGPL-3.0-or-later"
LABEL org.opencontainers.image.revision="${LABEL_REVISION}"
LABEL org.opencontainers.image.source="${LABEL_SOURCE}"
LABEL org.opencontainers.image.title="upx-ldap-notifier"
LABEL org.opencontainers.image.url="https://docs.software-univention.de/manual-5.0.html#introduction:Listener_notifier_replication"
LABEL org.opencontainers.image.vendor="Univention GmbH"
LABEL org.opencontainers.image.version="${LABEL_VERSION}"

# [EOF]
