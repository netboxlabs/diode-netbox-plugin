"""Unit tests for the serializer-aware supported-models gate."""
from circuits.models import Circuit
from django.test import TestCase

from netbox_diode_plugin.api.supported_models import extract_supported_models, get_serializer_for_model
from netbox_diode_plugin.api.transformer import _REVERSE_SIDE_PARENT_FK


class SerializerAwareGateTests(TestCase):
    """The gate classifies legal wire fields against the running serializer."""

    @classmethod
    def setUpTestData(cls):
        """Extract once; the function is process-cached."""
        cls.supported = extract_supported_models()

    def test_aliased_field_supported_with_source(self):
        """Moduletype 'attributes' is supported, backed by attribute_data."""
        info = self.supported["dcim.moduletype"]["fields"]["attributes"]
        self.assertEqual(info["source"], "attribute_data")
        self.assertEqual(info["type"], "JSONField")

    def test_every_entry_has_source_and_id(self):
        """Every fields entry carries source; id is present on every type."""
        for object_type, entry in self.supported.items():
            self.assertIn("id", entry["fields"], object_type)
            for wire, info in entry["fields"].items():
                self.assertIn("source", info, f"{object_type}.{wire}")

    def test_custom_fields_never_in_fields(self):
        """custom_fields stays owned by its dedicated path, not the gate."""
        for object_type, entry in self.supported.items():
            self.assertNotIn("custom_fields", entry["fields"], object_type)

    def test_serializer_only_fields(self):
        """Writable serializer fields with no model field are set aside."""
        self.assertIn("adopt_components", self.supported["dcim.module"]["serializer_only_fields"])
        self.assertIn("replicate_components", self.supported["dcim.module"]["serializer_only_fields"])
        self.assertIn("a_terminations", self.supported["dcim.cable"]["serializer_only_fields"])
        self.assertIn("b_terminations", self.supported["dcim.cable"]["serializer_only_fields"])

    def test_circuit_assignments_follows_the_serializer(self):
        """
        circuits.circuit.assignments is serializer-only only while NetBox writes it.

        NetBox 4.7.3 made the serializer field read-only, so from there on it is
        a stale wire like any other.
        """
        circuit = self.supported["circuits.circuit"]
        writable = not get_serializer_for_model(Circuit)().get_fields()["assignments"].read_only
        self.assertEqual("assignments" in circuit["serializer_only_fields"], writable)
        self.assertNotIn("assignments", circuit["fields"])

    def test_reverse_side_fields_stay_supported(self):
        """
        A reverse-side field is ingestable whether or not the serializer writes it.

        The nested object's own forward FK is what persists the relation, so
        NetBox making the serializer field read-only (dcim.modulebay
        installed_module, in 4.7.3) must not turn the shape into an ignored
        field.
        """
        for object_type, field in _REVERSE_SIDE_PARENT_FK:
            self.assertIn(field, self.supported[object_type]["fields"], object_type)

    def test_version_stale_wires_dropped(self):
        """Wires absent from this version's serializer are not supported."""
        fp = self.supported["dcim.frontport"]
        self.assertNotIn("rear_port", fp["fields"])
        self.assertNotIn("rear_port", fp["serializer_only_fields"])
        self.assertNotIn("rear_port_position", fp["fields"])
        self.assertNotIn("group", self.supported["tenancy.contact"]["fields"])

    def test_no_serializer_fallback(self):
        """Models without a serializer keep the legacy model-walk behavior."""
        entry = self.supported.get("core.managedfile")
        if entry is None:
            self.skipTest("core.managedfile not extracted on this version")
        self.assertEqual(entry["serializer_only_fields"], set())
        self.assertNotIn("file", entry["fields"])

    def test_every_type_has_serializer_only_key(self):
        """The new entry key exists for every extracted type."""
        for object_type, entry in self.supported.items():
            self.assertIn("serializer_only_fields", entry, object_type)
