#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
# SPDX-FileCopyrightText: 2024-2025 Univention GmbH
import logging
import signal
import sys
import time
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path

from kubernetes import client, config, watch
from kubernetes.client.rest import ApiException
from ldap3 import BASE, EXTERNAL, NONE, SASL, Connection, Server
from pydantic_settings import BaseSettings

LOG_FORMAT = "%(asctime)s %(levelname)-5s [%(module)s.%(funcName)s:%(lineno)d] %(message)s"
CSN_ANNOTATION = "ldap-leader-context-csn"

logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    pod_namespace: str
    pod_name: str
    lease_name: str
    legacy_lease_name: str | None = None
    lease_duration_seconds: int
    retry_period_seconds: int
    renew_deadline_seconds: int
    replica_count: int = 1
    ldap_uri: str = "ldapi:///var/run/slapd/ldapi"
    ldap_base_dn: str | None = None
    catchup_timeout_seconds: int = 60


def csns_by_sid(csns: Iterable[str]) -> dict[str, str]:
    """Index contextCSN values by their serverID.

    Args:
        csns: contextCSN values as returned by slapd.

    Returns:
        A mapping of serverID to CSN. Malformed values are dropped.
    """
    return {csn.split("#")[2]: csn for csn in csns if csn.count("#") == 3}


def is_caught_up(local: Iterable[str], reference: Iterable[str]) -> bool:
    """Check that the local server has seen every change the reference has seen.

    Args:
        local: contextCSN values of this server.
        reference: contextCSN values published by the last leader.

    Returns:
        True if the local CSN is equal or newer for every serverID of the reference.
    """
    local_by_sid = csns_by_sid(local)
    # Comparing the strings is enough because every field of a CSN has a fixed width.
    return all(local_by_sid.get(sid, "") >= csn for sid, csn in csns_by_sid(reference).items())


def publish_context_csn(lease: client.V1Lease, csn: list[str] | None) -> None:
    """Store the contextCSN on the lease, keeping the previous value if there is nothing to store.

    Args:
        lease: The lease to annotate.
        csn: contextCSN values of this server, as returned by read_local_context_csn.
    """
    if csn and lease.metadata is not None:
        lease.metadata.annotations = {**(lease.metadata.annotations or {}), CSN_ANNOTATION: ",".join(csn)}


def read_context_csn(uri: str, base_dn: str | None) -> list[str] | None:
    """Read the contextCSN values of a slapd through SASL EXTERNAL.

    Returns:
        The values, an empty list if the base entry has no contextCSN, or None if the base entry can't be read.
    """
    if not base_dn:
        return None
    try:
        server = Server(uri, get_info=NONE, connect_timeout=1)
        with Connection(
            server, authentication=SASL, sasl_mechanism=EXTERNAL, sasl_credentials="", receive_timeout=1
        ) as conn:
            # search() also returns False for a successful search without entries, so check the result code.
            conn.search(base_dn, "(objectClass=*)", search_scope=BASE, attributes=["contextCSN"])
            entries = [entry for entry in conn.response or [] if entry.get("type") == "searchResEntry"]
            if conn.result.get("result") != 0 or not entries:
                logger.warning("Could not read the local contextCSN: %s", conn.result.get("description"))
                return None
            return [value.decode() for entry in entries for value in entry["raw_attributes"].get("contextCSN", [])]
    except Exception as exc:
        logger.warning("Could not read the local contextCSN: %s", exc)
        return None


def setup_logging(log_level: str) -> None:
    logging.captureWarnings(True)
    formatter = logging.Formatter(fmt=LOG_FORMAT)
    handler = logging.StreamHandler()
    handler.setLevel(log_level)
    handler.setFormatter(formatter)
    logger = logging.getLogger()
    logger.setLevel(log_level)
    logger.addHandler(handler)


class LDAPLeaderElector:
    def __init__(
        self, settings: Settings, core_api: client.CoreV1Api, coordination_api: client.CoordinationV1Api
    ) -> None:
        self.settings = settings
        self.core_api = core_api
        self.coordination_api = coordination_api
        self.running = True
        self.is_currently_active = False
        self.is_currently_labeled_leader = False
        self.behind_since: float | None = None

    def handle_sigterm(self, signum, frame):
        """Handle SIGTERM signal by gracefully releasing the lease and waiting"""
        logger.info("Received SIGTERM, releasing lease and waiting before exit...")
        self.release_lease()

        # Wait for the lease duration to ensure the other pod can acquire it
        logger.info(f"Waiting {self.settings.lease_duration_seconds} seconds before exit...")
        time.sleep(self.settings.lease_duration_seconds)

        self.ensure_pod_is_hot_standby()

        self.running = False
        logger.info("Graceful shutdown complete")
        sys.exit(0)

    def ldap_database_exists(self) -> bool:
        search_dir = Path("/var/lib/univention-ldap/ldap/")
        return any(search_dir.rglob("data.*"))

    def read_local_context_csn(self) -> list[str] | None:
        """Read the contextCSN values of the local slapd, see read_context_csn."""
        return read_context_csn(self.settings.ldap_uri, self.settings.ldap_base_dn)

    def may_take_over(self, lease: client.V1Lease, local_csn: list[str] | None) -> bool:
        """Decide whether this pod may acquire a free lease.

        Args:
            lease: The current lease object.
            local_csn: The result of read_local_context_csn.

        Returns:
            True if the check is disabled, the pod is caught up, there is nothing to compare,
            or the catch-up timeout expired.
        """
        published = (lease.metadata.annotations or {}).get(CSN_ANNOTATION) if lease.metadata else None
        if self.settings.replica_count < 2 or self.settings.catchup_timeout_seconds <= 0 or not published:
            return True
        if local_csn is not None and is_caught_up(local_csn, published.split(",")):
            return True
        if self.behind_since is None:
            self.behind_since = time.monotonic()
            if local_csn is None:
                logger.error(
                    "Can't read the local contextCSN, so every takeover waits the full catch-up timeout of %ds",
                    self.settings.catchup_timeout_seconds,
                )
        waited = time.monotonic() - self.behind_since
        if waited >= self.settings.catchup_timeout_seconds:
            logger.error(
                "Taking over although behind the last leader after %ds: local=%s leader=%s",
                waited,
                local_csn,
                published,
            )
            return True
        logger.warning("Behind the last leader, waited %ds: local=%s leader=%s", waited, local_csn, published)
        return False

    def is_held_by_another_pod(self, lease: client.V1Lease) -> bool:
        """Check whether another pod holds the lease and renewed it recently enough.

        Args:
            lease: The lease to check.

        Returns:
            True if the lease is valid and held by someone else.
        """
        if lease.spec.holder_identity in (None, self.settings.pod_name) or lease.spec.renew_time is None:
            return False
        renewed_ago = datetime.now(timezone.utc) - lease.spec.renew_time.replace(tzinfo=timezone.utc)
        return renewed_ago <= timedelta(seconds=self.settings.lease_duration_seconds)

    def legacy_leader(self) -> str | None:
        """Find a primary of this StatefulSet that still leads through the legacy lease.

        Only needed to upgrade from chart versions that used the shared "ldap-primary-leader" lease. Remove it with
        LEGACY_LEASE_NAME once upgrades from those versions are no longer supported.

        Returns:
            The name of that pod, or None if there is none.
        """
        name = self.settings.legacy_lease_name
        if not name or name == self.settings.lease_name:
            return None
        try:
            lease = self.coordination_api.read_namespaced_lease(name=name, namespace=self.settings.pod_namespace)
        except ApiException as e:
            if e.status == 404:
                return None
            if e.status == 403:
                # A Role without access to the legacy lease won't fix itself, so don't block the election forever.
                logger.warning("Not allowed to read the legacy lease %s, ignoring it", name)
                return None
            logger.error("Failed to read the legacy lease %s, not taking over: %s", name, e.reason)
            raise
        holder = lease.spec.holder_identity
        statefulset = self.settings.pod_name.rsplit("-", 1)[0]
        if not holder or holder.rsplit("-", 1)[0] != statefulset or not self.is_held_by_another_pod(lease):
            return None
        return holder

    def ensure_lease(self):
        """Ensure the lease exists"""
        try:
            self.coordination_api.read_namespaced_lease(
                name=self.settings.lease_name, namespace=self.settings.pod_namespace
            )
        except ApiException as e:
            if not e.status == 404:
                raise
            lease = client.V1Lease(
                metadata=client.V1ObjectMeta(name=self.settings.lease_name, namespace=self.settings.pod_namespace),
                spec=client.V1LeaseSpec(
                    holder_identity=self.settings.pod_name,
                    lease_duration_seconds=self.settings.lease_duration_seconds,
                    renew_time=None,
                ),
            )
            self.coordination_api.create_namespaced_lease(namespace=self.settings.pod_namespace, body=lease)

    def acquire_or_renew(self):
        """Acquire or renew the lease"""
        if not self.ldap_database_exists():
            logger.info("No LDAP database files found. Pod is not eligible to become the leader.")
            self.ensure_pod_is_hot_standby()
            return False

        try:
            lease = self.coordination_api.read_namespaced_lease(
                name=self.settings.lease_name, namespace=self.settings.pod_namespace
            )
            # If we're not the current holder, we can only acquire if the lease has expired
            if self.is_held_by_another_pod(lease):
                self.behind_since = None
                self.ensure_pod_is_hot_standby()
                return False

            # ensure_lease creates the lease with us as holder, so a lease we never renewed doesn't count as ours
            if lease.spec.holder_identity != self.settings.pod_name or lease.spec.renew_time is None:
                legacy_leader = self.legacy_leader()
                if legacy_leader:
                    logger.info("Waiting for %s to give up the legacy lease", legacy_leader)
                    self.ensure_pod_is_hot_standby()
                    return False

            local_csn = self.read_local_context_csn()
            if lease.spec.holder_identity != self.settings.pod_name and not self.may_take_over(lease, local_csn):
                self.ensure_pod_is_hot_standby()
                return False

            # Try to update the lease with our identity
            lease.spec.holder_identity = self.settings.pod_name
            lease.spec.renew_time = datetime.now(timezone.utc).isoformat()
            publish_context_csn(lease, local_csn)

            self.coordination_api.replace_namespaced_lease(
                name=self.settings.lease_name, namespace=self.settings.pod_namespace, body=lease
            )
            self.behind_since = None
            return True
        except ApiException as e:
            logger.error(f"Failed to acquire/renew lease: {e}")
            return False

    def watch_lease(self):
        """Watch for lease changes"""
        w = watch.Watch()
        for event in w.stream(
            self.coordination_api.list_namespaced_lease,
            namespace=self.settings.pod_namespace,
            field_selector=f"metadata.name={self.settings.lease_name}",
        ):
            if not self.running:
                w.stop()
                return
            # Handle lease changes and attempt to acquire when appropriate
            self.handle_lease_event(event)

    def update_pod_leader_label(self, is_leader):
        """Update the pod's leader label for administrative visibility"""
        # Skip if no state change
        if is_leader == self.is_currently_labeled_leader:
            return

        try:
            label_value = "true" if is_leader else None
            self.core_api.patch_namespaced_pod(
                name=self.settings.pod_name,
                namespace=self.settings.pod_namespace,
                body={"metadata": {"labels": {"ldap-leader": label_value}}},
            )
            logger.info(f"Pod {self.settings.pod_name} {'labeled' if is_leader else 'unlabeled'} as leader")
            self.is_currently_labeled_leader = is_leader  # Update tracked state
        except ApiException as e:
            logger.error(f"Error updating pod leader label: {e}")

    def update_service_selector(self, make_active):
        """Update the service selector to point to this pod when it becomes the leader"""
        # Skip if not making active (e.g., on shutdown)
        if not make_active:
            return

        try:
            service_name = f"{self.settings.pod_name.rsplit('-', 1)[0]}"
            body = {"spec": {"selector": {"statefulset.kubernetes.io/pod-name": self.settings.pod_name}}}
            self.core_api.patch_namespaced_service(
                name=service_name, namespace=self.settings.pod_namespace, body=body, field_manager="leader-elector"
            )
            logger.info(f"Service selector {'updated to' if make_active else 'removed from'} {self.settings.pod_name}")
            self.is_currently_active = make_active  # Update tracked state
        except ApiException as e:
            logger.error(f"Error updating service selector: {e}")
            sys.exit(1)

    def ensure_pod_is_active_primary(self):
        """Configure pod as active primary"""
        self.update_pod_leader_label(True)
        self.update_service_selector(True)

    def ensure_pod_is_hot_standby(self):
        """Configure pod as hot standby"""
        self.update_pod_leader_label(False)
        self.update_service_selector(False)

    def release_lease(self):
        """Release the lease if we're the holder"""
        try:
            lease = self.coordination_api.read_namespaced_lease(
                name=self.settings.lease_name, namespace=self.settings.pod_namespace
            )
            if lease.spec.holder_identity == self.settings.pod_name:
                lease.spec.holder_identity = None
                lease.spec.renew_time = None
                # Writes since the last renewal are not in the annotation yet. slapd may already be stopping,
                # so this is best effort and keeps the previous value if the read fails.
                publish_context_csn(lease, self.read_local_context_csn())
                self.coordination_api.replace_namespaced_lease(
                    name=self.settings.lease_name, namespace=self.settings.pod_namespace, body=lease
                )
        except ApiException:
            logger.error("Failed to release lease", exc_info=True)

    def run(self):
        """Main execution logic"""
        logger.info(f"Starting leader election for pod {self.settings.pod_name}")
        self.ensure_lease()

        while self.running:
            try:
                is_leader = self.acquire_or_renew()
                if is_leader:
                    self.ensure_pod_is_active_primary()
                else:
                    self.ensure_pod_is_hot_standby()
                    # Wait shorter time if we're not the leader
                    time.sleep(self.settings.retry_period_seconds)
                    continue

                # If we're leader, wait until near lease expiration before renewing
                time.sleep(self.settings.renew_deadline_seconds)

            except ApiException:
                logger.error("Failed to acquire/renew lease", exc_info=True)
                self.ensure_pod_is_hot_standby()
                time.sleep(self.settings.retry_period_seconds)


def main() -> None:
    setup_logging(log_level="INFO")
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()
    elector = LDAPLeaderElector(Settings(), client.CoreV1Api(), client.CoordinationV1Api())
    signal.signal(signal.SIGTERM, elector.handle_sigterm)
    elector.run()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        logger.error("Fatal error in leader election", exc_info=True)
        sys.exit(1)
