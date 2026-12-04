"""Tests for how the whole-payload fingerprint treats lists and dicts."""
from django.test import SimpleTestCase

from netbox_diode_plugin.api.matcher import _fingerprint_all

# A Juniper Mist Network Template as a site's JSON custom field holds it:
# "archive.files" is a number in one entry and an empty string in the other.
SYSLOG_FILES = [
    {"archive": {"files": 5, "size": "2m"}, "file": "messages"},
    {"archive": {"files": "", "size": ""}, "file": "security"},
]


def _site(files):
    return {
        "name": "5587",
        "slug": "5587",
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
