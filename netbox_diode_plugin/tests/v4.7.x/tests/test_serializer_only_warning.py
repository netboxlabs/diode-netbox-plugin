"""E2E: serializer-only fields get a specific, non-fatal warning."""
from types import SimpleNamespace
from unittest import mock

from dcim.models import Module
from utilities.testing import APITestCase

from netbox_diode_plugin.api.authentication import DiodeOAuth2Authentication
from netbox_diode_plugin.api.transformer import SERIALIZER_ONLY_FIELD_WARNING
from netbox_diode_plugin.plugin_config import get_diode_user


class SerializerOnlyWarningE2ETests(APITestCase):
    """Ingesting a serializer-only field warns specifically and still applies."""

    def setUp(self):
        """Mock OAuth2 introspection so the Diode API endpoints accept requests."""
        super().setUp()
        self.diff_url = "/netbox/api/plugins/diode/generate-diff/"
        self.apply_url = "/netbox/api/plugins/diode/apply-change-set/"
        self.auth = {"HTTP_AUTHORIZATION": "Bearer mocked_oauth_token"}
        diode_user = SimpleNamespace(
            user=get_diode_user(),
            token_scopes=["netbox:read", "netbox:write"],
            token_data={"scope": "netbox:read netbox:write"},
        )
        p = mock.patch.object(
            DiodeOAuth2Authentication, "_introspect_token", return_value=diode_user
        )
        p.start()
        self.addCleanup(p.stop)

    def test_module_replicate_components_warns_specifically_and_applies(self):
        """
        A create-time option is dropped with the specific message; the module lands.

        The option is a module's because that one is serializer-only on every
        NetBox this tree runs on: circuits.circuit.assignments stopped being
        writable in NetBox 4.7.3, which makes it an ordinary stale wire there.
        """
        device = {
            "name": "so-dev-2",
            "device_type": {
                "model": "so-dtype-2",
                "manufacturer": {"name": "so-manu-2"},
            },
            "role": {"name": "so-role-2"},
            "site": {"name": "so-site-2"},
        }
        payload = {
            "timestamp": 1,
            "object_type": "dcim.module",
            "entity": {"module": {
                "device": device,
                "module_bay": {"name": "so-bay-2", "device": device},
                "module_type": {"model": "so-mtype-2", "manufacturer": {"name": "so-manu-2"}},
                "replicate_components": False,
            }},
        }
        r1 = self.client.post(self.diff_url, data=payload, format="json", **self.auth)
        self.assertEqual(r1.status_code, 200)
        cs = r1.json().get("change_set", {})
        self.assertIn(SERIALIZER_ONLY_FIELD_WARNING, str(cs.get("warnings")))
        r2 = self.client.post(self.apply_url, data=cs, format="json", **self.auth)
        self.assertEqual(r2.status_code, 200)
        self.assertTrue(Module.objects.filter(device__name="so-dev-2").exists())

    def test_unknown_stale_wire_keeps_generic_warning(self):
        """A version-stale wire (dcim.frontport.rear_port, not serializer-only) keeps the generic text."""
        payload = {
            "timestamp": 1,
            "object_type": "dcim.frontport",
            "entity": {"front_port": {
                "name": "so-fp-1",
                "type": "8p8c",
                "rear_port": {"name": "so-rp-1"},
                "device": {
                    "name": "so-dev-1",
                    "device_type": {
                        "model": "so-dtype-1",
                        "manufacturer": {"name": "so-manu-1"},
                    },
                    "role": {"name": "so-role-1"},
                    "site": {"name": "so-site-1"},
                },
            }},
        }
        r = self.client.post(self.diff_url, data=payload, format="json", **self.auth)
        self.assertEqual(r.status_code, 200)
        warnings = str(r.json().get("change_set", {}).get("warnings"))
        self.assertIn("Ignored unsupported field.", warnings)
        self.assertNotIn(SERIALIZER_ONLY_FIELD_WARNING, warnings)
