# SPDX-License-Identifier: AGPL-3.0-only
# SPDX-FileCopyrightText: 2026 Univention GmbH

from univention.testing.helm.base import Base

ELECTOR = "spec.template.spec.containers[?@.name=='leader-elector']"
STATEFULSET = "templates/statefulset-primary.yaml"


class TestLeaderElector(Base):
    template_file = STATEFULSET

    def test_leader_elector_mounts_the_ldap_data_and_socket_read_only(self, helm, chart_path):
        statefulset = self.helm_template_file(helm, chart_path, {}, self.template_file)

        elector = statefulset.findone(ELECTOR)
        main = statefulset.findone("spec.template.spec.containers[?@.name=='main']")
        data_mount = "volumeMounts[?@.mountPath=='/var/lib/univention-ldap']"

        assert elector.findone(data_mount)["readOnly"] is True
        assert not main.findone(data_mount).get("readOnly", False)
        assert elector.findone("volumeMounts[?@.name=='shared-run']")["readOnly"] is True


class TestLeaderElectionLease(Base):
    template_file = "templates/serviceaccount.yaml"

    def render(self, helm, chart_path, values: dict) -> tuple[dict, dict]:
        """Render the elector's env values and the Role's verbs per lease name."""
        statefulset = self.helm_template_file(helm, chart_path, values, STATEFULSET)
        env = {entry["name"]: entry.get("value") for entry in statefulset.findone(ELECTOR)["env"]}
        role = helm.helm_template(chart_path, values, self.template_file).get_resource(kind="Role")
        grants = {
            name: set(rule["verbs"])
            for rule in role["rules"]
            if rule["resources"] == ["leases"]
            for name in rule.get("resourceNames", [])
        }
        return env, grants

    def test_role_grants_the_lease_of_the_release_and_reading_the_legacy_lease(self, helm, chart_path):
        env, grants = self.render(helm, chart_path, {})

        assert env["LEASE_NAME"] == "release-name-ldap-server-primary-leader"
        assert env["LEGACY_LEASE_NAME"] == "ldap-primary-leader"
        assert grants == {
            "release-name-ldap-server-primary-leader": {"get", "update", "watch"},
            "ldap-primary-leader": {"get"},
        }

    def test_legacy_lease_name_needs_no_migration(self, helm, chart_path):
        env, grants = self.render(
            helm, chart_path, {"ldapServer": {"leaderElector": {"leaseName": "ldap-primary-leader"}}}
        )

        assert env["LEASE_NAME"] == "ldap-primary-leader"
        assert "LEGACY_LEASE_NAME" not in env
        assert grants == {"ldap-primary-leader": {"get", "update", "watch"}}
