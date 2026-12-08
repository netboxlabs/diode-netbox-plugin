"""Tests for how the whole-payload fingerprint treats lists and dicts."""
import json
from types import SimpleNamespace
from unittest import mock

from core.models import ObjectType
from dcim.models import Site
from django.test import SimpleTestCase
from extras.models import CustomField
from extras.models.customfields import CustomFieldTypeChoices
from rest_framework import status
from utilities.testing import APITestCase

from netbox_diode_plugin.api.authentication import DiodeOAuth2Authentication
from netbox_diode_plugin.api.matcher import _fingerprint_all
from netbox_diode_plugin.plugin_config import get_diode_user

# A Juniper Mist Network Template as a site's JSON custom field holds it:
# "archive.files" is a number in one entry and an empty string in the other.
SYSLOG_FILES = [
    {"archive": {"files": 5, "size": "2m"}, "file": "messages"},
    {"archive": {"files": "", "size": ""}, "file": "security"},
]


def _site(files):
    return {
        "name": "Site A",
        "slug": "site-a",
        "custom_fields": {
            "mist_site_local_context": {"network_template": {"remote_syslog": {"files": files}}},
        },
    }


class FingerprintAllListsTestCase(SimpleTestCase):
    """The whole-payload fingerprint of list and dict values."""

    def test_list_mixing_number_and_string_values_fingerprints(self):
        """A list whose entries hold a number and a string at one key does not raise."""
        self.assertIsInstance(_fingerprint_all(_site(SYSLOG_FILES), "dcim.site"), int)

    def test_list_order_changes_fingerprint(self):
        """Lists keep their order: the same entries in another order are another value."""
        self.assertNotEqual(
            _fingerprint_all(_site(SYSLOG_FILES), "dcim.site"),
            _fingerprint_all(_site(SYSLOG_FILES[::-1]), "dcim.site"),
        )

    def test_dict_key_order_does_not_change_fingerprint(self):
        """Dict key order never matters, also for a dict inside a list."""
        reordered = [{"file": "messages", "archive": {"size": "2m", "files": 5}}, SYSLOG_FILES[1]]
        self.assertEqual(
            _fingerprint_all(_site(SYSLOG_FILES), "dcim.site"),
            _fingerprint_all(_site(reordered), "dcim.site"),
        )

    def test_tuple_fingerprints_like_the_same_list(self):
        """A tuple is a list: a tuple of dicts fingerprints like the list of the same dicts."""
        self.assertEqual(
            _fingerprint_all({"files": tuple(SYSLOG_FILES)}, "dcim.site"),
            _fingerprint_all({"files": SYSLOG_FILES}, "dcim.site"),
        )


class PlanSiteWithMixedListTestCase(APITestCase):
    """Planning a site whose JSON custom field holds a list that mixes value types."""

    def setUp(self):
        """Authenticate as the Diode user and add a JSON custom field to sites."""
        user = SimpleNamespace(
            user=get_diode_user(),
            token_scopes=["netbox:read", "netbox:write"],
            token_data={"scope": "netbox:read netbox:write"},
        )
        patcher = mock.patch.object(DiodeOAuth2Authentication, "_introspect_token", return_value=user)
        patcher.start()
        self.addCleanup(patcher.stop)
        field = CustomField.objects.create(name="local_context", type=CustomFieldTypeChoices.TYPE_JSON)
        field.object_types.set([ObjectType.objects.get_for_model(Site)])

    def test_two_copies_of_the_site_plan_as_one_site(self):
        """The device and its rack both carry the site: the plan holds one site with the list as sent."""
        site = {
            "name": "Site A",
            "slug": "site-a",
            "custom_fields": {"local_context": {"json": json.dumps({"files": SYSLOG_FILES})}},
        }
        payload = {
            "timestamp": 1,
            "object_type": "dcim.device",
            "entity": {
                "device": {
                    "name": "Device A",
                    "role": {"name": "Role A"},
                    "site": site,
                    "rack": {"name": "Rack A", "site": site},
                    "device_type": {"model": "Model A", "manufacturer": {"name": "Manufacturer A"}},
                },
            },
        }
        response = self.client.post(
            "/netbox/api/plugins/diode/generate-diff/",
            data=payload,
            format="json",
            HTTP_AUTHORIZATION="Bearer mocked_oauth_token",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        changes = (response.json().get("change_set") or {}).get("changes", [])
        sites = [c for c in changes if c.get("object_type") == "dcim.site"]
        self.assertEqual(len(sites), 1, changes)
        self.assertEqual(sites[0]["data"]["custom_fields"]["local_context"], {"files": SYSLOG_FILES})
