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
