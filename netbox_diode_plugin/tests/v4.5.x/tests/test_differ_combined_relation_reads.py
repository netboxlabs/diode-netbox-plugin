"""The planner's read of an existing row, with plan_combine_relation_reads on and off."""
import copy

from core.models import ObjectType
from dcim.models import (
    Device,
    DeviceRole,
    DeviceType,
    Interface,
    Manufacturer,
    Module,
    ModuleBay,
    ModuleType,
    Site,
    VirtualDeviceContext,
)
from django.apps import apps
from django.conf import settings
from django.db import connections
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from extras.models import Tag
from ipam.models import ASN, RIR, VLAN, VRF, IPAddress, Prefix
from virtualization.models import Cluster, ClusterType, VirtualMachine, VMInterface
from wireless.models import WirelessLAN

from netbox_diode_plugin.api.differ import prechange_data_from_instance


def combined_reads(on):
    """Set plan_combine_relation_reads for the duration of a block."""
    config = copy.deepcopy(settings.PLUGINS_CONFIG)
    config["netbox_diode_plugin"]["plan_combine_relation_reads"] = on
    return override_settings(PLUGINS_CONFIG=config)


def fresh(obj):
    """The row as the planner gets it: loaded from the database, nothing cached on it."""
    return type(obj).objects.get(pk=obj.pk)


class CombinedRelationReadTests(TestCase):
    """
    The setting changes how the row is read, never what is read.

    The planner compares this read with the payload, so any difference, in a
    value or in the order of the keys (the order of ``before`` in a plan), is
    a spurious update on every run.
    """

    @classmethod
    def setUpTestData(cls):
        """One row per shape the read treats differently."""
        cls.site = Site.objects.create(name="crr-site", slug="crr-site")
        mfr = Manufacturer.objects.create(name="crr-mfr", slug="crr-mfr")
        dt = DeviceType.objects.create(manufacturer=mfr, model="crr-dt", slug="crr-dt")
        role = DeviceRole.objects.create(name="crr-role", slug="crr-role")
        cls.device = Device.objects.create(name="crr-dev", site=cls.site, device_type=dt, role=role)
        cls.tags = [Tag.objects.create(name=f"crr-t{i}", slug=f"crr-t{i}") for i in range(2)]
        cls.device.tags.set(cls.tags)
        vlans = [VLAN.objects.create(vid=100 + i, name=f"crr-v{i}") for i in range(3)]
        vrf = VRF.objects.create(name="crr-vrf")
        lag = Interface.objects.create(device=cls.device, name="crr-lag", type="lag")
        cls.full = Interface.objects.create(
            device=cls.device, name="crr-full", type="1000base-t", mode="tagged",
            lag=lag, untagged_vlan=vlans[0], vrf=vrf,
        )
        cls.full.tagged_vlans.set(vlans[1:])
        cls.full.tags.set(cls.tags)
        cls.full.vdcs.set([
            VirtualDeviceContext.objects.create(device=cls.device, name="crr-vdc", status="active"),
        ])
        cls.full.wireless_lans.set([WirelessLAN.objects.create(ssid="crr-wlan")])
        cls.bare = Interface.objects.create(device=cls.device, name="crr-bare", type="1000base-t")

        rir = RIR.objects.create(name="crr-rir", slug="crr-rir")
        cls.site.asns.set([ASN.objects.create(asn=65001, rir=rir)])
        cls.site.tags.set(cls.tags[:1])
        cls.ip = IPAddress.objects.create(address="10.99.0.1/24", assigned_object=cls.full, vrf=vrf)
        cls.prefix = Prefix.objects.create(prefix="10.99.0.0/24", scope=cls.site)

        cluster = Cluster.objects.create(
            name="crr-cluster",
            type=ClusterType.objects.create(name="crr-ct", slug="crr-ct"),
        )
        vm = VirtualMachine.objects.create(name="crr-vm", cluster=cluster)
        cls.vm_iface = VMInterface.objects.create(virtual_machine=vm, name="crr-eth0", mode="tagged")
        cls.vm_iface.tagged_vlans.set(vlans[1:])

        cls.typed_tag = Tag.objects.create(name="crr-typed", slug="crr-typed")
        cls.typed_tag.object_types.set([ObjectType.objects.get_for_model(Device)])

        cls.bay = ModuleBay.objects.create(device=cls.device, name="crr-bay")
        Module.objects.create(
            device=cls.device, module_bay=cls.bay,
            module_type=ModuleType.objects.create(manufacturer=mfr, model="crr-card"),
        )

    def _read(self, obj, on):
        with combined_reads(on):
            return prechange_data_from_instance(fresh(obj))

    def test_every_shape_reads_the_same_with_and_without_the_setting(self):
        """Same values, same key order, for every kind of field the read handles."""
        tag_ids = sorted(t.pk for t in self.tags)
        shapes = {
            "interface with every relation": (self.full, {"tags": tag_ids, "device": self.device.pk}),
            "interface with only a device": (self.bare, {"tagged_vlans": [], "lag": None}),
            "tagged device": (self.device, {"tags": tag_ids}),
            "site with ASNs and tags": (self.site, {"tags": tag_ids[:1]}),
            "IP address on an interface": (self.ip, {"assigned_object_type": "dcim.interface"}),
            "prefix scoped to a site": (self.prefix, {"scope_type": "dcim.site"}),
            "VM interface with tagged VLANs": (self.vm_iface, {}),
            "tag limited to object types": (self.typed_tag, {"object_types": ["dcim.device"]}),
            "module bay holding a module": (self.bay, {}),
        }
        for label, (obj, sample) in shapes.items():
            with self.subTest(label):
                off = self._read(obj, False)
                on = self._read(obj, True)
                self.assertEqual(on, off)
                self.assertEqual(list(on), list(off), "key order changed")
                for key, value in sample.items():
                    self.assertEqual(off.get(key), value, f"{key} is not the shape this case needs")

    def test_a_fully_related_interface_is_read_in_one_query(self):
        """Parent ids come from the row; the four relations come in one query."""
        self._read(self.full, True)  # warm the process-wide caches the read also uses
        row = fresh(self.full)
        with combined_reads(True), self.assertNumQueries(1):
            prechange_data_from_instance(row)

    def test_inside_a_branch_the_relations_are_read_on_the_branch_connection(self):
        """
        Each part of the combined read is routed as today's read is.

        The branch is not provisioned: provisioning runs a transaction of its
        own, which a TestCase cannot host. The router picks the connection
        before any schema is touched, so counting queries per connection is
        enough. A read of the many-to-many link tables themselves would go to
        the default connection here, because those tables are not branch-aware.

        The branch's connection is a separate session, so it cannot see the
        rows this test created. Only a read that loads no parent object can
        run here at all; today's read fails on its first parent.
        """
        if not apps.is_installed("netbox_branching"):
            self.skipTest("netbox_branching plugin not installed")
        from netbox_branching.models import Branch
        from netbox_branching.utilities import activate_branch

        branch = Branch(name="crr-branch")
        branch.save(provision=False)
        branch_connection = connections[branch.connection_name]
        self.addCleanup(branch_connection.close)
        warm, row = fresh(self.full), fresh(self.full)  # loaded before the branch is active

        with combined_reads(True), activate_branch(branch):
            prechange_data_from_instance(warm)
            with CaptureQueriesContext(connections["default"]) as on_default, \
                    CaptureQueriesContext(branch_connection) as on_branch:
                prechange_data_from_instance(row)

        self.assertEqual([q["sql"] for q in on_default.captured_queries], [])
        self.assertEqual(len(on_branch.captured_queries), 1, on_branch.captured_queries)
