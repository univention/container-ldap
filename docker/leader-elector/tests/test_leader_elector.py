# SPDX-License-Identifier: AGPL-3.0-only
# SPDX-FileCopyrightText: 2026 Univention GmbH

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import leader_elector
import pytest
from kubernetes import client
from kubernetes.client.rest import ApiException
from leader_elector import CSN_ANNOTATION, LDAPLeaderElector, Settings, is_caught_up

OLD_1 = "20261207122854.561379Z#000000#001#000000"
NEW_1 = "20261207130000.000000Z#000000#001#000000"
OLD_2 = "20261207144035.907340Z#000000#002#000000"
NEW_2 = "20261207150000.000000Z#000000#002#000000"


def make_elector(replica_count: int = 2, timeout: int = 60) -> tuple[LDAPLeaderElector, MagicMock]:
    """Create an elector with mocked Kubernetes APIs and an existing LDAP database."""
    settings = Settings(
        pod_namespace="ns",
        pod_name="primary-0",
        lease_name="ldap-primary-leader",
        lease_duration_seconds=15,
        retry_period_seconds=5,
        renew_deadline_seconds=10,
        replica_count=replica_count,
        catchup_timeout_seconds=timeout,
    )
    coordination_api = MagicMock()
    elector = LDAPLeaderElector(settings, MagicMock(), coordination_api)
    elector.ldap_database_exists = lambda: True
    return elector, coordination_api


def make_lease(holder: str | None, renewed_ago: int | None, published: str | None) -> client.V1Lease:
    """Create a lease, renewed_ago=None for a released lease and published=None for no CSN annotation."""
    renew_time = None if renewed_ago is None else datetime.now(timezone.utc) - timedelta(seconds=renewed_ago)
    return client.V1Lease(
        metadata=client.V1ObjectMeta(
            name="ldap-primary-leader",
            annotations=None if published is None else {CSN_ANNOTATION: published},
        ),
        spec=client.V1LeaseSpec(holder_identity=holder, lease_duration_seconds=15, renew_time=renew_time),
    )


@pytest.fixture
def clock(monkeypatch):
    """Control time.monotonic of the elector."""
    now = [1000.0]
    monkeypatch.setattr(leader_elector.time, "monotonic", lambda: now[0])
    return now


@pytest.mark.parametrize(
    ("local", "reference", "expected"),
    [
        ([OLD_1, OLD_2], [OLD_1, OLD_2], True),
        ([NEW_1, NEW_2], [OLD_1, OLD_2], True),
        (
            ["20261207122854.561379Z#000001#001#000000", OLD_2],
            ["20261207122854.561379Z#000002#001#000000", OLD_2],
            False,
        ),
        ([OLD_1], [OLD_1, OLD_2], False),
        ([OLD_1, OLD_2], [OLD_1], True),
        ([OLD_1, "garbage"], [OLD_1, "garbage"], True),
    ],
    ids=["equal", "newer", "behind-on-one-sid", "missing-sid", "extra-local-sid", "malformed"],
)
def test_is_caught_up(local, reference, expected):
    assert is_caught_up(local, reference) is expected


class FakeConnection:
    """Stand-in for ldap3.Connection that answers every search with a fixed result."""

    response: list = []
    result: dict = {}

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def search(self, *args, **kwargs):
        return False


BASE_ENTRY = {"type": "searchResEntry", "raw_attributes": {}}
SUCCESS = {"result": 0, "description": "success"}


@pytest.mark.parametrize(
    ("response", "result", "expected"),
    [
        ([{**BASE_ENTRY, "raw_attributes": {"contextCSN": [OLD_1.encode(), OLD_2.encode()]}}], SUCCESS, [OLD_1, OLD_2]),
        ([BASE_ENTRY], SUCCESS, []),
        ([], {"result": 32, "description": "noSuchObject"}, None),
    ],
    ids=["csn", "no-csn", "no-such-object"],
)
def test_read_context_csn(monkeypatch, response, result, expected):
    monkeypatch.setattr(FakeConnection, "response", response)
    monkeypatch.setattr(FakeConnection, "result", result)
    monkeypatch.setattr(leader_elector, "Connection", FakeConnection)

    assert leader_elector.read_context_csn("ldapi:///nowhere", "dc=example") == expected


def test_may_take_over_with_a_single_primary():
    elector, _ = make_elector(replica_count=1)
    assert elector.may_take_over(make_lease(None, None, NEW_1), [OLD_1]) is True


@pytest.mark.parametrize("local_csn", [[OLD_1, OLD_2], None])
def test_may_take_over_waits_until_the_timeout(clock, local_csn):
    elector, _ = make_elector(timeout=60)
    lease = make_lease(None, None, f"{OLD_1},{NEW_2}")

    assert elector.may_take_over(lease, local_csn) is False
    clock[0] += 59
    assert elector.may_take_over(lease, local_csn) is False
    clock[0] += 1
    assert elector.may_take_over(lease, local_csn) is True


def test_acquire_does_not_take_a_free_lease_while_behind():
    elector, api = make_elector()
    api.read_namespaced_lease.return_value = make_lease(None, None, f"{OLD_1},{NEW_2}")
    elector.read_local_context_csn = lambda: [OLD_1, OLD_2]

    assert elector.acquire_or_renew() is False
    api.replace_namespaced_lease.assert_not_called()


def test_acquire_takes_a_free_lease_when_caught_up_and_publishes_the_csn():
    elector, api = make_elector()
    api.read_namespaced_lease.return_value = make_lease("primary-1", 60, f"{OLD_1},{OLD_2}")
    elector.read_local_context_csn = lambda: [NEW_1, OLD_2]

    assert elector.acquire_or_renew() is True
    lease = api.replace_namespaced_lease.call_args.kwargs["body"]
    assert lease.spec.holder_identity == "primary-0"
    assert lease.metadata.annotations[CSN_ANNOTATION] == f"{NEW_1},{OLD_2}"


def test_the_wait_starts_over_when_another_pod_took_the_lease_meanwhile(clock):
    elector, api = make_elector(timeout=60)
    elector.read_local_context_csn = lambda: [OLD_1, OLD_2]
    free = make_lease(None, None, f"{OLD_1},{NEW_2}")
    api.read_namespaced_lease.return_value = free
    assert elector.acquire_or_renew() is False

    clock[0] += 50
    api.read_namespaced_lease.return_value = make_lease("primary-1", 5, f"{OLD_1},{NEW_2}")
    assert elector.acquire_or_renew() is False

    clock[0] += 20
    api.read_namespaced_lease.return_value = free
    assert elector.acquire_or_renew() is False
    api.replace_namespaced_lease.assert_not_called()


@pytest.mark.parametrize(
    ("local_csn", "expected"),
    [([NEW_1, NEW_2], f"{NEW_1},{NEW_2}"), (None, f"{OLD_1},{OLD_2}")],
    ids=["readable", "unreadable"],
)
def test_release_publishes_the_csn_for_the_next_leader(local_csn, expected):
    elector, api = make_elector()
    api.read_namespaced_lease.return_value = make_lease("primary-0", 5, f"{OLD_1},{OLD_2}")
    elector.read_local_context_csn = lambda: local_csn

    elector.release_lease()

    lease = api.replace_namespaced_lease.call_args.kwargs["body"]
    assert lease.spec.holder_identity is None
    assert lease.metadata.annotations[CSN_ANNOTATION] == expected


def make_legacy_elector() -> tuple[LDAPLeaderElector, MagicMock]:
    """Create an elector of the release "release" that still knows the legacy lease."""
    elector, api = make_elector()
    elector.settings.pod_name = "release-ldap-server-primary-1"
    elector.settings.lease_name = "release-ldap-server-primary-leader"
    elector.settings.legacy_lease_name = "ldap-primary-leader"
    return elector, api


def legacy_response(legacy: tuple[str, int] | ApiException) -> client.V1Lease | ApiException:
    """Build the legacy lease from (holder, renewed_ago) when the test runs, so renew_time is not stale."""
    return legacy if isinstance(legacy, ApiException) else make_lease(*legacy, published=None)


@pytest.mark.parametrize(
    ("legacy", "expected"),
    [
        (("release-ldap-server-primary-0", 5), "release-ldap-server-primary-0"),
        (("release-ldap-server-primary-0", 60), None),
        (("other-ldap-server-primary-0", 5), None),
        (ApiException(status=404), None),
        (ApiException(status=403), None),
    ],
    ids=["held", "expired", "other-release", "missing", "forbidden"],
)
def test_legacy_leader(legacy, expected):
    elector, api = make_legacy_elector()
    api.read_namespaced_lease.side_effect = [legacy_response(legacy)]

    assert elector.legacy_leader() == expected


@pytest.mark.parametrize(
    "legacy",
    [("release-ldap-server-primary-0", 5), ApiException(status=500)],
    ids=["held", "unreadable"],
)
def test_a_new_lease_is_not_taken_while_the_legacy_lease_may_be_held(legacy):
    elector, api = make_legacy_elector()
    elector.read_local_context_csn = lambda: None
    created_by_ensure_lease = make_lease("release-ldap-server-primary-1", None, None)
    api.read_namespaced_lease.side_effect = [created_by_ensure_lease, legacy_response(legacy)]

    assert elector.acquire_or_renew() is False
    api.replace_namespaced_lease.assert_not_called()
