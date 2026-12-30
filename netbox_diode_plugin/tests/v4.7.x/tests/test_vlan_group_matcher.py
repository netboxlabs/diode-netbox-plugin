#!/usr/bin/env python
# Copyright 2026 NetBox Labs, Inc.
"""Reproduction tests for issue netboxlabs/diode#624: Group-scoped ipam.vlan matching."""

from django.core.cache import cache as django_cache
from django.test import TestCase
from ipam.models import VLAN, VLANGroup

from netbox_diode_plugin.api.common import UnresolvedReference
from netbox_diode_plugin.api.matcher import _find_obj_cache_key, find_existing_object


class GroupScopedVLANMatcherTests(TestCase):
    """Verify matching and cache keying for Group-scoped ipam.vlan objects."""

    @classmethod
    def setUpTestData(cls):
        """Seed two VLAN groups with identically named/numbered VLANs."""
        cls.group_a = VLANGroup.objects.create(name="HQ Bruxelles - HiLDE", slug="hq-bruxelles-hilde")
        cls.group_b = VLANGroup.objects.create(name="HQ Antwerp - HiLDE", slug="hq-antwerp-hilde")
        cls.vlan_a = VLAN.objects.create(vid=100, name="CORP_DATA", group=cls.group_a)
        cls.vlan_b = VLAN.objects.create(vid=100, name="CORP_DATA", group=cls.group_b)

    def setUp(self):
        """Clear Django cache between tests."""
        django_cache.clear()

    def tearDown(self):
        """Clear Django cache between tests."""
        django_cache.clear()

    def test_resolved_group_pk_matches_existing_vlan(self):
        """Control: when group is already a resolved PK, find_existing_object matches."""
        found = find_existing_object(
            {"vid": 100, "name": "CORP_DATA", "group": self.group_a.pk},
            "ipam.vlan",
        )
        self.assertEqual(found, self.vlan_a)

    def test_dict_group_ref_matches_existing_vlan(self):
        """BUG #624 (part 1): nested dict group ref must still match the existing VLAN."""
        found = find_existing_object(
            {"vid": 100, "name": "CORP_DATA", "group": {"name": self.group_a.name}},
            "ipam.vlan",
        )
        self.assertEqual(found, self.vlan_a)

    def test_dict_group_ref_not_found_returns_none(self):
        """Nested dict group ref that does not exist yet must return None."""
        found = find_existing_object(
            {"vid": 100, "name": "CORP_DATA", "group": {"name": "Does Not Exist"}},
            "ipam.vlan",
        )
        self.assertIsNone(found)

    def test_dict_group_ref_non_identifying_fields_returns_none(self):
        """Nested dict group ref with no identifying fields must return None."""
        found = find_existing_object(
            {"vid": 100, "name": "CORP_DATA", "group": {"description": "unmatched desc"}},
            "ipam.vlan",
        )
        self.assertIsNone(found)

    def test_cache_key_distinguishes_dict_group_refs(self):
        """BUG #624 (part 2a): different nested dict group refs must not share a cache key."""
        key_a = _find_obj_cache_key(
            {"vid": 100, "name": "CORP_DATA", "group": {"name": self.group_a.name}},
            "ipam.vlan",
        )
        key_b = _find_obj_cache_key(
            {"vid": 100, "name": "CORP_DATA", "group": {"name": self.group_b.name}},
            "ipam.vlan",
        )
        self.assertNotEqual(key_a, key_b)

    def test_cache_key_distinguishes_unresolved_group_refs(self):
        """BUG #624 (part 2b): different UnresolvedReference UUIDs must not share a cache key."""
        key_a = _find_obj_cache_key(
            {"vid": 100, "name": "CORP_DATA", "group": UnresolvedReference("ipam.vlangroup", "uuid-a")},
            "ipam.vlan",
        )
        key_b = _find_obj_cache_key(
            {"vid": 100, "name": "CORP_DATA", "group": UnresolvedReference("ipam.vlangroup", "uuid-b")},
            "ipam.vlan",
        )
        self.assertNotEqual(key_a, key_b)
