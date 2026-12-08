#!/usr/bin/env python
# Copyright 2026 NetBox Labs, Inc.
"""Diode NetBox Plugin - Tests for the search-index bypass."""

import importlib
import sys
from unittest import mock

from dcim.models import Site
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db.models.signals import post_save
from django.test import TestCase, override_settings
from extras.models import CachedValue

from netbox_diode_plugin.api import search_index_bypass


def _plugins_config_with_bypass():
    plugins_config = dict(settings.PLUGINS_CONFIG)
    plugins_config["netbox_diode_plugin"] = {
        **plugins_config["netbox_diode_plugin"],
        "apply_bypass_search_indexing": True,
    }
    return plugins_config


class _SearchSignalsMissingADependency:
    """Import finder: netbox.search.signals exists but one of its own imports is missing."""

    def find_spec(self, fullname, path=None, target=None):
        # Any other module: no spec, so the next finder on sys.meta_path handles it.
        if fullname == "netbox.search.signals":
            raise ModuleNotFoundError("No module named 'missing_dependency'", name="missing_dependency")


class SearchIndexBypassTestCase(TestCase):
    """bypass_search_indexing() with apply_bypass_search_indexing enabled."""

    def setUp(self):
        """Reload the module with the setting on; restore the signal registry after."""
        # The module reads the setting and swaps the post_save receiver once, at import.
        receivers = list(post_save.receivers)

        # NetBox 4.7 hands indexing to an RQ job when a worker is alive; index inline instead.
        patcher = mock.patch("netbox.search.deferred.any_workers_for_queue", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

        def restore():
            post_save.receivers = receivers
            post_save.sender_receivers_cache.clear()
            importlib.reload(search_index_bypass)

        self.addCleanup(restore)
        self._reload_with_bypass()

    def _reload_with_bypass(self):
        with override_settings(PLUGINS_CONFIG=_plugins_config_with_bypass()):
            importlib.reload(search_index_bypass)

    def _create_site_and_check_indexed(self, name):
        # NetBox >= 4.7 indexes after commit; run the on_commit callbacks.
        with self.captureOnCommitCallbacks(execute=True):
            site = Site.objects.create(name=name, slug=name)
        return CachedValue.objects.filter(
            object_type=ContentType.objects.get_for_model(Site),
            object_id=site.pk,
        ).exists()

    def test_save_inside_bypass_is_not_indexed(self):
        """A save inside bypass_search_indexing() writes no search cache entry."""
        with search_index_bypass.bypass_search_indexing():
            indexed = self._create_site_and_check_indexed("bypassed-site")
        self.assertFalse(indexed)

    def test_save_outside_bypass_is_indexed(self):
        """A save outside bypass_search_indexing() is still indexed."""
        self.assertTrue(self._create_site_and_check_indexed("indexed-site"))

    def test_missing_netbox_receiver_logs_a_warning_and_wraps_nothing(self):
        """With NetBox's search receiver gone, enabling the bypass warns and indexes nothing."""
        post_save.disconnect(search_index_bypass._guarded_handler)
        with self.assertLogs(search_index_bypass.logger, "WARNING") as logs:
            self._reload_with_bypass()
        self.assertEqual(
            logs.output,
            [
                "WARNING:netbox_diode_plugin.api.search_index_bypass:"
                "apply_bypass_search_indexing is enabled, but NetBox's search caching "
                "receiver is not connected to post_save; the bypass has no effect."
            ],
        )
        self.assertFalse(self._create_site_and_check_indexed("unindexed-site"))

    def test_import_error_inside_netbox_search_signals_is_raised(self):
        """A dependency missing inside netbox.search.signals fails the import; no silent fallback."""
        finders = [_SearchSignalsMissingADependency(), *sys.meta_path]
        with mock.patch.dict(sys.modules), mock.patch.object(sys, "meta_path", finders):
            sys.modules.pop("netbox.search.signals", None)
            with self.assertRaises(ModuleNotFoundError) as raised:
                self._reload_with_bypass()
        self.assertEqual(raised.exception.name, "missing_dependency")
