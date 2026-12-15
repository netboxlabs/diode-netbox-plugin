#!/usr/bin/env python
# Copyright 2026 NetBox Labs, Inc.
"""Diode NetBox Plugin - device-configs API tests."""

import base64
import gzip
from types import SimpleNamespace
from unittest import mock

from dcim.models import Device, DeviceRole, DeviceType, Manufacturer, Site, VirtualChassis
from django.conf import settings
from django.test import override_settings
from rest_framework import status
from utilities.testing import APITestCase

from netbox_diode_plugin.api import device_config
from netbox_diode_plugin.api.authentication import DiodeOAuth2Authentication
from netbox_diode_plugin.plugin_config import get_diode_user

CALLS: list[dict] = []


def recording_handler(device, **kwargs):
    """Record the call and report a new revision."""
    CALLS.append({"device": device, **kwargs})
    return SimpleNamespace(created=True)


def unchanged_handler(device, **kwargs):
    """Report that the store already had the config."""
    CALLS.append({"device": device, **kwargs})
    return SimpleNamespace(created=False)


def skipping_handler(device, **kwargs):
    """Store nothing, as a store does for an empty or oversize config."""
    CALLS.append({"device": device, **kwargs})


def failing_handler(device, **kwargs):
    """Fail for one device only."""
    CALLS.append({"device": device, **kwargs})
    if device.name == "bad":
        raise RuntimeError("store unavailable")
    return SimpleNamespace(created=True)


def _handler(name):
    return f"{__name__}.{name}"


def _plugin_settings(**overrides):
    merged = {**settings.PLUGINS_CONFIG}
    merged["netbox_diode_plugin"] = {**merged.get("netbox_diode_plugin", {}), **overrides}
    return override_settings(PLUGINS_CONFIG=merged)


def _b64(value: bytes) -> str:
    return base64.b64encode(value).decode()


class ExtractDeviceConfigTestCase(APITestCase):
    """Decoding the config of a device entity."""

    def test_decodes_base64_and_removes_the_field(self):
        """Blobs are decoded, metadata is kept, and config leaves the entity."""
        entity = {"name": "r1", "config": {"running": _b64(b"hostname r1\n"), "metadata": {"a": 1}}}
        out = device_config.extract_device_config(entity)
        self.assertEqual(out["running"], b"hostname r1\n")
        self.assertIsNone(out["startup"])
        self.assertIsNone(out["candidate"])
        self.assertEqual(out["metadata"], {"a": 1})
        self.assertNotIn("config", entity)

    def test_absent_or_empty_config_is_none(self):
        """No config, or a config with no blob, gives None."""
        self.assertIsNone(device_config.extract_device_config({"name": "r1"}))
        self.assertIsNone(device_config.extract_device_config({"config": {"running": ""}}))
        self.assertIsNone(device_config.extract_device_config({"config": {"metadata": {"a": 1}}}))

    def test_text_that_is_not_base64_is_refused(self):
        """Only proto JSON (base64) is accepted; plain text is an error, not a guess."""
        with self.assertRaises(device_config.InvalidDeviceConfig):
            device_config.extract_device_config({"config": {"running": "hostname r1\n"}})
        with self.assertRaises(device_config.InvalidDeviceConfig):
            device_config.extract_device_config({"config": "hostname r1"})


class GzipDeviceConfigTestCase(APITestCase):
    """The gzip config encoding."""

    def test_gzip_blobs_are_decompressed(self):
        """Each blob is unzipped after its base64 decoding."""
        entity = {"config": {"running": _b64(gzip.compress(b"hostname r1\n")), "startup": ""}}
        out = device_config.extract_device_config(entity, device_config.ENCODING_GZIP)
        self.assertEqual(out["running"], b"hostname r1\n")
        self.assertIsNone(out["startup"])

    def test_a_blob_that_is_not_gzip_is_refused(self):
        """Plain bytes under the gzip encoding are an error."""
        with self.assertRaises(device_config.InvalidDeviceConfig):
            device_config.extract_device_config(
                {"config": {"running": _b64(b"hostname r1\n")}}, device_config.ENCODING_GZIP
            )

    def test_a_gzip_bomb_is_refused(self):
        """Decompression stops one byte past the limit."""
        bomb = gzip.compress(b"\0" * (device_config.MAX_CONFIG_BYTES + 1))
        with self.assertRaises(device_config.InvalidDeviceConfig) as ctx:
            device_config.extract_device_config({"config": {"running": _b64(bomb)}}, device_config.ENCODING_GZIP)
        self.assertIn("larger than", str(ctx.exception))


class ResolveHandlerTestCase(APITestCase):
    """Choosing the config store handler."""

    def test_setting_wins(self):
        """A configured dotted path is imported."""
        with _plugin_settings(device_config_handler=_handler("recording_handler")):
            self.assertIs(device_config.resolve_handler(), recording_handler)

    def test_unset_is_none(self):
        """No setting: no handler, whatever plugins are installed."""
        with _plugin_settings(device_config_handler=None):
            self.assertIsNone(device_config.resolve_handler())

    def test_handler_that_cannot_be_imported_is_none(self):
        """A wrong path is logged and treated as no handler."""
        with _plugin_settings(device_config_handler="no.such.module.handler"):
            self.assertIsNone(device_config.resolve_handler())


class DeviceConfigsAPITestCase(APITestCase):
    """The device-configs endpoint."""

    def setUp(self):
        """Mock the OAuth introspection and create the existing devices."""
        self.url = f"/{settings.BASE_PATH}api/plugins/diode/device-configs/"
        self.authorization_header = {"HTTP_AUTHORIZATION": "Bearer mocked_oauth_token"}
        self._set_scopes(["netbox:read", "netbox:write"])
        CALLS.clear()

        self.site = Site.objects.create(name="Site A", slug="site-a")
        manufacturer = Manufacturer.objects.create(name="Acme", slug="acme")
        self.device_type = DeviceType.objects.create(manufacturer=manufacturer, model="Model X", slug="model-x")
        self.role = DeviceRole.objects.create(name="Leaf", slug="leaf")
        self.leaf1 = self._device("leaf1")

    def tearDown(self):
        """Stop the introspection mock."""
        self.introspect_patcher.stop()
        super().tearDown()

    def _set_scopes(self, scopes):
        if getattr(self, "introspect_patcher", None):
            self.introspect_patcher.stop()
        user = SimpleNamespace(user=get_diode_user(), token_scopes=scopes, token_data={"scope": " ".join(scopes)})
        self.introspect_patcher = mock.patch.object(DiodeOAuth2Authentication, "_introspect_token", return_value=user)
        self.introspect_patcher.start()

    def _device(self, name, **kwargs):
        return Device.objects.create(
            name=name, site=self.site, device_type=self.device_type, role=self.role, **kwargs
        )

    @staticmethod
    def _entry(name, running=b"hostname\n", **extra):
        device = {
            "name": name,
            "device_type": {"model": "Model X", "manufacturer": {"name": "Acme"}},
            "role": {"name": "Leaf"},
            "site": {"name": "Site A"},
            "status": "active",
            "config": {
                "running": _b64(running),
                "startup": _b64(running),
                "metadata": {"collected_at": "2026-12-08T00:00:00Z"},
            },
            **extra,
        }
        return {"id": f"e-{name}", "object_type": "dcim.device", "entity": {"device": device}}

    def _post(self, entries, expected=status.HTTP_200_OK, **headers):
        response = self.client.post(
            self.url, data={"entities": entries}, format="json", **self.authorization_header, **headers
        )
        self.assertEqual(response.status_code, expected, response.content)
        return response.json()

    def test_existing_device_config_is_stored(self):
        """The handler gets the matched device, the decoded blobs and the metadata."""
        with _plugin_settings(device_config_handler=_handler("recording_handler")):
            results = self._post([self._entry("leaf1", b"hostname leaf1\n")])["results"]
        self.assertEqual(results, [{"id": "e-leaf1", "status": "stored", "device_id": self.leaf1.pk}])
        self.assertEqual(len(CALLS), 1)
        call = CALLS[0]
        self.assertEqual(call["device"], self.leaf1)
        self.assertEqual(call["running"], b"hostname leaf1\n")
        self.assertEqual(call["startup"], b"hostname leaf1\n")
        self.assertIsNone(call["candidate"])
        self.assertEqual(call["metadata"], {"collected_at": "2026-12-08T00:00:00Z"})

    def test_gzip_encoded_request_is_stored(self):
        """With config_encoding gzip, the handler gets the decompressed config."""
        entry = self._entry("leaf1")
        entry["entity"]["device"]["config"] = {"running": _b64(gzip.compress(b"hostname leaf1\n"))}
        with _plugin_settings(device_config_handler=_handler("recording_handler")):
            response = self.client.post(
                self.url, data={"entities": [entry], "config_encoding": "gzip"}, format="json",
                **self.authorization_header,
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertEqual(response.json()["results"][0]["status"], "stored")
        self.assertEqual(CALLS[0]["running"], b"hostname leaf1\n")

    def test_unknown_config_encoding_is_refused(self):
        """Only identity and gzip are accepted."""
        with _plugin_settings(device_config_handler=_handler("recording_handler")):
            response = self.client.post(
                self.url, data={"entities": [self._entry("leaf1")], "config_encoding": "br"}, format="json",
                **self.authorization_header,
            )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(CALLS, [])

    def test_unchanged_and_skipped_are_reported(self):
        """The handler's result decides between stored, unchanged and skipped."""
        with _plugin_settings(device_config_handler=_handler("unchanged_handler")):
            unchanged = self._post([self._entry("leaf1")])["results"][0]
        with _plugin_settings(device_config_handler=_handler("skipping_handler")):
            skipped = self._post([self._entry("leaf1")])["results"][0]
        self.assertEqual(unchanged["status"], "unchanged")
        self.assertEqual(skipped["status"], "skipped")

    def test_unknown_device_is_not_found_and_nothing_is_created(self):
        """A device that NetBox does not have is reported, not created."""
        devices = Device.objects.count()
        with _plugin_settings(device_config_handler=_handler("recording_handler")):
            results = self._post([self._entry("new-leaf")])["results"]
        self.assertEqual(results, [{"id": "e-new-leaf", "status": "device_not_found"}])
        self.assertEqual(CALLS, [])
        self.assertEqual(Device.objects.count(), devices)

    def test_changed_attributes_change_nothing_in_netbox(self):
        """Attributes that differ from NetBox only locate the device; they are not applied."""
        with _plugin_settings(device_config_handler=_handler("recording_handler")):
            results = self._post([self._entry("leaf1", serial="CHANGED-123")])["results"]
        self.assertEqual(results[0]["status"], "stored")
        self.leaf1.refresh_from_db()
        self.assertEqual(self.leaf1.serial, "")

    def test_virtual_chassis_member_gets_its_own_config(self):
        """A member entity nests its chassis master; the config goes to the member."""
        master = self._device("stack-1")
        vc = VirtualChassis.objects.create(name="stack", master=master)
        Device.objects.filter(pk=master.pk).update(virtual_chassis=vc, vc_position=1)
        member = self._device("stack-2", virtual_chassis=vc, vc_position=2)
        master_ref = {
            "name": "stack-1",
            "device_type": {"model": "Model X", "manufacturer": {"name": "Acme"}},
            "role": {"name": "Leaf"},
            "site": {"name": "Site A"},
        }
        entry = self._entry(
            "stack-2", b"hostname stack-2\n",
            virtual_chassis={"name": "stack", "master": master_ref},
            vc_position=2,
        )
        with _plugin_settings(device_config_handler=_handler("recording_handler")):
            results = self._post([entry])["results"]
        self.assertEqual(results[0]["status"], "stored", results)
        self.assertEqual(results[0]["device_id"], member.pk)
        self.assertEqual(CALLS[0]["device"], member)

    def test_member_with_a_deferred_master_step_gets_its_own_config(self):
        """A master deferred step sorted last does not take the member's config."""
        master = self._device("stack-1")
        vc = VirtualChassis.objects.create(name="stack", master=master)
        Device.objects.filter(pk=master.pk).update(virtual_chassis=vc, vc_position=1)
        member = self._device("stack-2", virtual_chassis=vc, vc_position=2)
        master_ref = {
            "name": "stack-1",
            "device_type": {"model": "Model X", "manufacturer": {"name": "Acme"}},
            "role": {"name": "Leaf"},
            "site": {"name": "Site A"},
            "vc_position": 1,
        }
        entry = self._entry(
            "stack-2", b"hostname stack-2\n",
            virtual_chassis={"name": "stack", "master": master_ref},
            vc_position=2,
        )
        with _plugin_settings(device_config_handler=_handler("recording_handler")):
            results = self._post([entry])["results"]
        self.assertEqual(results[0]["status"], "stored", results)
        self.assertEqual(results[0]["device_id"], member.pk)
        self.assertEqual(CALLS[0]["device"], member)

    def _nodes(self, *devices):
        return [{"_object_type": "dcim.device", "_instance": d} for d in devices]

    def test_find_device_does_not_depend_on_node_order(self):
        """The entity's device is found by its name, wherever its node sorts."""
        master = self._device("stack-1")
        for order in ([self.leaf1, master, master], [master, self.leaf1, master]):
            with mock.patch.object(device_config, "transform_proto_json", return_value=self._nodes(*order)):
                self.assertEqual(device_config.find_device({"name": "leaf1"}), self.leaf1)

    def test_find_device_does_not_guess(self):
        """No name, no matched device or two devices of that name give None."""
        other_site = Site.objects.create(name="Site B", slug="site-b")
        twin = Device.objects.create(name="LEAF1", site=other_site, device_type=self.device_type, role=self.role)
        cases = [
            ({}, self._nodes(self.leaf1)),
            ({"name": "leaf1"}, self._nodes(self._device("stack-1"))),
            ({"name": "leaf1"}, self._nodes(self.leaf1, twin)),
        ]
        for entity_data, nodes in cases:
            with mock.patch.object(device_config, "transform_proto_json", return_value=nodes) as transform:
                self.assertIsNone(device_config.find_device(entity_data))
            if not entity_data:
                transform.assert_not_called()

    def test_a_failing_device_does_not_stop_the_batch(self):
        """Each device is delivered on its own."""
        bad = self._device("bad")
        with _plugin_settings(device_config_handler=_handler("failing_handler")):
            results = self._post([self._entry("bad"), self._entry("leaf1")])["results"]
        self.assertEqual(results[0]["status"], "error")
        self.assertEqual(results[0]["device_id"], bad.pk)
        self.assertEqual(results[0]["detail"], "config store failed: internal error")
        self.assertNotIn("store unavailable", str(results), "exception text stays in the log")
        self.assertEqual(results[1]["status"], "stored")

    def test_a_device_that_cannot_be_matched_does_not_stop_the_batch(self):
        """An unexpected match error is an error for that entity only."""
        real_find = device_config.find_device

        def find(entity_data):
            if entity_data.get("name") == "broken":
                raise ValueError("bad custom field")
            return real_find(entity_data)

        with _plugin_settings(device_config_handler=_handler("recording_handler")), \
                mock.patch.object(device_config, "find_device", side_effect=find):
            results = self._post([self._entry("broken"), self._entry("leaf1")])["results"]
        self.assertEqual(results[0]["status"], "error")
        self.assertEqual(results[0]["detail"], "device match failed: internal error")
        self.assertNotIn("bad custom field", str(results), "exception text stays in the log")
        self.assertEqual(results[1]["status"], "stored")
        self.assertEqual(results[1]["device_id"], self.leaf1.pk)

    def test_no_handler_answers_every_entity(self):
        """Without a config store, nothing is matched or stored."""
        with _plugin_settings(device_config_handler=None), \
                mock.patch.object(device_config, "find_device") as find:
            results = self._post([self._entry("leaf1"), self._entry("leaf2")])["results"]
        self.assertEqual(
            results, [{"id": "e-leaf1", "status": "no_handler"}, {"id": "e-leaf2", "status": "no_handler"}]
        )
        find.assert_not_called()

    def test_bad_entities_are_errors(self):
        """Another object type, bad base64 or a missing entity is an error for that entity."""
        site = {"id": "s", "object_type": "dcim.site", "entity": {"site": {"name": "Site A"}}}
        bad_b64 = self._entry("leaf1")
        bad_b64["entity"]["device"]["config"]["running"] = "not base64!"
        missing = {"id": "m", "object_type": "dcim.device"}
        with _plugin_settings(device_config_handler=_handler("recording_handler")):
            results = self._post([site, bad_b64, missing])["results"]
        self.assertEqual([r["status"] for r in results], ["error", "error", "error"])
        self.assertEqual(CALLS, [])

    def test_read_scope_is_refused(self):
        """Storing a config is a write."""
        self._set_scopes(["netbox:read"])
        with _plugin_settings(device_config_handler=_handler("recording_handler")):
            self._post([self._entry("leaf1")], expected=status.HTTP_403_FORBIDDEN)
        self.assertEqual(CALLS, [])

    def test_branch_is_refused(self):
        """The config store is not branch-aware, so a branch request is refused."""
        with _plugin_settings(device_config_handler=_handler("recording_handler")), \
                mock.patch("netbox_diode_plugin.api.views._active_branch", return_value=object()):
            body = self._post([self._entry("leaf1")], expected=status.HTTP_400_BAD_REQUEST)
        self.assertIn("branch", body["errors"]["request"])
        self.assertEqual(CALLS, [])

    def test_too_large_request_is_413(self):
        """A body over DATA_UPLOAD_MAX_MEMORY_SIZE tells the caller to send less."""
        with _plugin_settings(device_config_handler=_handler("recording_handler")), \
                override_settings(DATA_UPLOAD_MAX_MEMORY_SIZE=1000):
            self._post([self._entry("leaf1", b"x" * 2000)], expected=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        self.assertEqual(CALLS, [])

    def test_empty_request_is_refused(self):
        """The request needs entities."""
        self._post([], expected=status.HTTP_400_BAD_REQUEST)
