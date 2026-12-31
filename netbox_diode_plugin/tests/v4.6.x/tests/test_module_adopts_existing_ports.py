#!/usr/bin/env python
# Copyright 2026 NetBox Labs, Inc.
"""Diode NetBox Plugin - Tests: a created module adopts the ports its device already has."""

from types import SimpleNamespace
from unittest import mock

from core.models import ObjectChange, ObjectType
from dcim.models import (
    ConsolePort,
    ConsolePortTemplate,
    Device,
    DeviceRole,
    DeviceType,
    Interface,
    InterfaceTemplate,
    Manufacturer,
    Module,
    ModuleBay,
    ModuleBayTemplate,
    ModuleType,
    Site,
)
from django.db import connection
from extras.choices import CustomFieldTypeChoices
from extras.models import CustomField, Tag
from utilities.testing import APITestCase

from netbox_diode_plugin.api import applier, change_log_buffer
from netbox_diode_plugin.api.authentication import DiodeOAuth2Authentication
from netbox_diode_plugin.plugin_config import get_diode_user


class ModuleAdoptsExistingPortsTestCase(APITestCase):
    """
    NetBox creates a module's ports from its type's templates, and refuses a duplicate name.

    Discovery often reports the ports first, so the module has to take the ports
    that are already there, and nothing else on the device.
    """

    url = "/netbox/api/plugins/diode/bulk-plan-apply/"

    def setUp(self):
        """A device with two bays, and module types with and without templates."""
        super().setUp()
        diode_user = SimpleNamespace(
            user=get_diode_user(),
            token_scopes=["netbox:read", "netbox:write"],
            token_data={"scope": "netbox:read netbox:write"},
        )
        introspect = mock.patch.object(DiodeOAuth2Authentication, "_introspect_token", return_value=diode_user)
        introspect.start()
        self.addCleanup(introspect.stop)

        self.manufacturer = Manufacturer.objects.create(name="mp-mfr", slug="mp-mfr")
        self.device = Device.objects.create(
            name="mp-device",
            site=Site.objects.create(name="mp-site", slug="mp-site"),
            role=DeviceRole.objects.create(name="mp-role", slug="mp-role"),
            device_type=DeviceType.objects.create(manufacturer=self.manufacturer, model="mp-dt", slug="mp-dt"),
        )
        self.bay_a, self.bay_b = (
            ModuleBay.objects.create(device=self.device, name=name, position=name) for name in ("A", "B")
        )
        self._module_type("plain")
        self._module_type("ports", ports=("{module}1", "{module}2"))
        self._module_type("bays", bays=("A", "B"))
        self._module_type("ports-and-bays", ports=("{module}1",), bays=("A", "B"))

    def _module_type(self, model, ports=(), bays=()):
        module_type = ModuleType.objects.create(manufacturer=self.manufacturer, model=model)
        for name in ports:
            InterfaceTemplate.objects.create(module_type=module_type, name=name, type="1000base-t")
        for name in bays:
            ModuleBayTemplate.objects.create(module_type=module_type, name=name, position=name)
        return module_type

    def _interface(self, name, **kwargs):
        return Interface.objects.create(
            device=self.device, name=name, type="10gbase-t", description="discovered", **kwargs)

    def _device_ref(self):
        return {"name": "mp-device", "site": {"name": "mp-site"}}

    def _module(self, model, bay="A", **extra):
        return {
            "device": self._device_ref(),
            "module_bay": {"device": self._device_ref(), "name": bay},
            "module_type": {"manufacturer": {"name": "mp-mfr"}, "model": model},
            **extra,
        }

    def _send(self, *entities):
        """Plan and apply entities in one request; return their results."""
        response = self.client.post(self.url, format="json", HTTP_AUTHORIZATION="Bearer mocked", data={"entities": [
            {"id": str(n), "object_type": f"dcim.{kind.replace('_', '')}", "entity": {kind: entity}}
            for n, (kind, entity) in enumerate(entities)
        ]})
        self.assertIn(response.status_code, (200, 207), response.content)
        return response.json()["results"]

    def _send_ok(self, *entities):
        results = self._send(*entities)
        for result in results:
            self.assertFalse(result.get("errors"), result.get("errors"))
        return results

    def _owners(self, model=Interface):
        """Each component's name and the bay of the module that owns it."""
        return sorted(
            model.objects.filter(device=self.device).values_list("name", "module__module_bay__name"),
            key=str,
        )

    def test_existing_ports_are_linked_and_kept(self):
        """The ports go to the module as they are, instead of the module being refused."""
        ports = [self._interface("A1"), self._interface("A2")]
        self._send_ok(("module", self._module("ports")))
        self.assertEqual(self._owners(), [("A1", "A"), ("A2", "A")])
        for port in ports:
            port.refresh_from_db()
            self.assertEqual((port.type, port.description), ("10gbase-t", "discovered"))

    def test_missing_ports_are_still_created(self):
        """Only one port exists: it is linked, and the other comes from the template."""
        existing = self._interface("A1")
        self._send_ok(("module", self._module("ports")))
        self.assertEqual(self._owners(), [("A1", "A"), ("A2", "A")])
        self.assertEqual(Interface.objects.get(device=self.device, module__isnull=False, name="A1"), existing)
        self.assertEqual(Interface.objects.get(device=self.device, name="A2").type, "1000base-t")

    def test_a_port_naming_its_module_is_linked(self):
        """The shape discovery sends: the port carries the module it sits on."""
        self._interface("A1")
        self._send_ok(("interface", {
            "device": self._device_ref(), "name": "A1", "type": "10gbase-t", "module": self._module("ports"),
        }))
        self.assertEqual(self._owners(), [("A1", "A"), ("A2", "A")])

    def test_ports_and_module_in_one_request(self):
        """A port read before the module was created stays linked when it is written after."""
        port = {"device": self._device_ref(), "name": "A1", "type": "10gbase-t"}
        self._send_ok(
            ("interface", port),
            ("module", self._module("ports")),
            ("interface", {**port, "description": "second"}),
            ("interface", port),
        )
        self.assertEqual(self._owners(), [("A1", "A"), ("A2", "A")])

    def test_sending_it_again_changes_nothing(self):
        """The module that adopted its ports plans no further change."""
        self._interface("A1")
        self._send_ok(("module", self._module("ports")))
        result, = self._send_ok(("module", self._module("ports")))
        changes = [c for c in result["change_set"]["changes"] if c["change_type"] != "noop"]
        self.assertEqual(changes, [])

    def test_a_port_kind_other_than_interfaces(self):
        """Every kind NetBox names once per device is adopted the same way."""
        ConsolePortTemplate.objects.create(module_type=self._module_type("console"), name="con{module}")
        existing = ConsolePort.objects.create(device=self.device, name="conA", description="discovered")
        self._send_ok(("module", self._module("console")))
        self.assertEqual(self._owners(ConsolePort), [("conA", "A")])
        existing.refresh_from_db()
        self.assertEqual(existing.description, "discovered")

    def test_a_module_in_a_nested_bay_adopts_its_port(self):
        """A {module} token per level is filled in before the names are compared."""
        self._module_type("carrier", bays=("sub",))
        self._module_type("nested", ports=("{module}/{module}/1",))
        self._send_ok(("module", self._module("carrier")))
        self._interface("A/sub/1")
        self._send_ok(("module", self._module("nested", bay="sub")))
        self.assertEqual(self._owners(), [("A/sub/1", "sub")])

    def test_placeholders_that_cannot_be_filled_adopt_nothing(self):
        """Two {module} tokens in a bay one level deep: NetBox's answer stands, whatever it is."""
        self._module_type("nested", ports=("{module}/{module}/1",))
        self._interface("A/A/1")
        self.assertFalse(applier._module_adopts_ports({
            "device": self.device.pk, "module_bay": self.bay_a.pk,
            "module_type": ModuleType.objects.get(model="nested").pk,
        }))

    def _tagged_port(self):
        port = self._interface("A1")
        port.tags.add(Tag.objects.create(name="mp-tag", slug="mp-tag"))
        return port

    def _bridged_type(self):
        """A module type whose first port is bridged to its second."""
        module_type = self._module_type("bridged", ports=("{module}1", "{module}2"))
        first, second = InterfaceTemplate.objects.filter(module_type=module_type).order_by("name")
        InterfaceTemplate.objects.filter(pk=first.pk).update(bridge=second)

    def _buffered(self, *entities):
        """Send with apply_buffer_change_logging on, which writes the changelog itself."""
        with mock.patch.object(change_log_buffer, "get_plugin_config", return_value=True), \
             self.captureOnCommitCallbacks(execute=True):
            self._send_ok(*entities)

    def _assert_logged(self, port, *changed):
        """The port's changelog entries, oldest first, each say that only these fields changed."""
        entries = ObjectChange.objects.filter(
            changed_object_id=port.pk, changed_object_type__model="interface").order_by("pk")
        logged = []
        for entry in entries:
            before, after = entry.prechange_data, entry.postchange_data
            self.assertIsNotNone(before)
            self.assertEqual(before["tags"], ["mp-tag"])
            logged.append({k for k in after if before.get(k) != after[k]} - {"last_updated"})
        self.assertEqual(logged, list(changed))
        self.assertIsNone(entries[0].prechange_data["module"])

    def test_the_changelog_says_only_the_module_changed(self):
        """
        An adopted port is logged with the state it had before.

        A port logged without one reads as changed in every field, and
        branching then overwrites edits made to it elsewhere.
        """
        port = self._tagged_port()
        self._send_ok(("module", self._module("ports")))
        self._assert_logged(port, {"module"})

    def test_the_buffered_changelog_says_only_the_module_changed(self):
        """The same with apply_buffer_change_logging on."""
        port = self._tagged_port()
        self._buffered(("module", self._module("ports")))
        self._assert_logged(port, {"module"})

    def test_the_changelog_of_a_port_the_module_also_bridges(self):
        """NetBox saves such a port a second time, which is logged as a change of the bridge alone."""
        self._bridged_type()
        port = self._tagged_port()
        self._send_ok(("module", self._module("bridged")))
        self._assert_logged(port, {"module"}, {"bridge"})

    def test_the_buffered_changelog_of_a_port_the_module_also_bridges(self):
        """The buffer keeps one entry for both saves, starting from the state before the first."""
        self._bridged_type()
        port = self._tagged_port()
        self._buffered(("module", self._module("bridged")))
        self._assert_logged(port, {"module", "bridge"})

    def test_a_port_netbox_rejects_after_adopting_it_is_an_error_not_a_crash(self):
        """NetBox validates a bridged port after saving the module; the entity fails, not the request."""
        module_type = self._module_type("bridged", ports=("{module}1",))
        bridge = InterfaceTemplate.objects.create(module_type=module_type, name="{module}9", type="bridge")
        InterfaceTemplate.objects.filter(module_type=module_type, name="{module}1").update(bridge=bridge)
        self._interface("A1", rf_role="ap")  # only wireless interfaces may have a role
        result, = self._send(("module", self._module("bridged")))
        self.assertIn("rf_role", str(result["errors"]))
        self.assertFalse(Module.objects.filter(device=self.device).exists())
        self.assertEqual(self._owners(), [("A1", None)])

    def test_the_modules_own_values_are_stored(self):
        """Tags and custom fields survive the adopting create on every NetBox version."""
        field = CustomField.objects.create(name="mp_note", type=CustomFieldTypeChoices.TYPE_TEXT)
        field.object_types.set([ObjectType.objects.get_for_model(Module)])
        Tag.objects.create(name="mp-tag", slug="mp-tag")
        self._interface("A1")
        self._send_ok(("module", self._module(
            "ports", serial="SER-1", tags=[{"name": "mp-tag"}], custom_fields={"mp_note": {"text": "kept"}})))
        module = Module.objects.get(device=self.device)
        self.assertEqual(module.serial, "SER-1")
        self.assertEqual([t.name for t in module.tags.all()], ["mp-tag"])
        self.assertEqual(module.custom_field_data["mp_note"], "kept")

    def test_the_devices_own_bays_are_never_taken(self):
        """An inner bay may share a device bay's name; both exist afterwards, as before."""
        self._send_ok(("module", self._module("bays")))
        self.assertEqual(self._owners(ModuleBay), [("A", "A"), ("A", None), ("B", "A"), ("B", None)])
        for bay in (self.bay_a, self.bay_b):
            bay.refresh_from_db()
            self.assertIsNone(bay.module_id)

    def test_a_bay_name_alone_does_not_make_a_module_adopt(self):
        """The type has ports too, but none is taken: ports and inner bays are all created."""
        self._send_ok(("module", self._module("ports-and-bays")))
        self.assertEqual(self._owners(), [("A1", "A")])
        self.assertEqual(self._owners(ModuleBay), [("A", "A"), ("A", None), ("B", "A"), ("B", None)])

    def test_ports_and_bays_that_both_clash_are_refused(self):
        """NetBox cannot adopt the port alone, so the module is refused and nothing moves."""
        self._interface("A1")
        result, = self._send(("module", self._module("ports-and-bays")))
        self.assertTrue(result["errors"])
        self.assertFalse(Module.objects.filter(device=self.device).exists())
        self.assertEqual(self._owners(), [("A1", None)])
        self.assertEqual(self._owners(ModuleBay), [("A", None), ("B", None)])

    def test_a_port_of_another_module_is_not_taken(self):
        """A port that already belongs to a module stays there, and a free one stays free."""
        other = Module.objects.create(
            device=self.device, module_bay=self.bay_b, module_type=ModuleType.objects.get(model="plain"))
        self._interface("A1", module=other)
        self._interface("A2")
        result, = self._send(("module", self._module("ports")))
        self.assertTrue(result["errors"])
        self.assertEqual(self._owners(), [("A1", "B"), ("A2", None)])

    def test_without_a_clash_the_ports_come_from_the_templates(self):
        """An unrelated port is left alone and the module gets its own, as before."""
        self._interface("mgmt")
        self._send_ok(("module", self._module("ports")))
        self.assertEqual(self._owners(), [("A1", "A"), ("A2", "A"), ("mgmt", None)])

    def test_a_type_without_templates_costs_one_query(self):
        """What discovery creates today pays for one lookup and nothing else."""
        data = {
            "device": self.device.pk, "module_bay": self.bay_a.pk,
            "module_type": ModuleType.objects.get(model="plain").pk,
        }
        queries = []

        def record(execute, sql, params, many, context):
            queries.append(sql)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(record):
            self.assertFalse(applier._module_adopts_ports(data))
        self.assertEqual(len(queries), 1, queries)

    def test_references_that_cannot_be_read_adopt_nothing(self):
        """NetBox's own error is the one to report, so the check never raises."""
        ports = ModuleType.objects.get(model="ports").pk
        self._interface("A1")
        for data in (
            {},
            {"module_type": "x"},
            {"module_type": {"model": "ports"}},
            {"module_type": ports},
            {"module_type": ports, "module_bay": 0, "device": self.device.pk},
            {"module_type": ports, "module_bay": self.bay_a.pk},
            {"module_type": ports, "module_bay": self.bay_a.pk, "device": "x"},
        ):
            self.assertFalse(applier._module_adopts_ports(data), data)
