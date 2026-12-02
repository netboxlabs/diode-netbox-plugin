#!/usr/bin/env python
# Copyright 2026 NetBox Labs, Inc.
"""Diode NetBox Plugin - GetDefaultBranch API Tests."""

import logging
from types import SimpleNamespace
from unittest import mock

from django.apps import apps
from rest_framework import status
from utilities.testing import APITestCase

from netbox_diode_plugin.api.authentication import DiodeOAuth2Authentication
from netbox_diode_plugin.models import Setting
from netbox_diode_plugin.plugin_config import get_diode_user

logger = logging.getLogger(__name__)


class GetDefaultBranchViewTestCase(APITestCase):
    """Test cases for GetDefaultBranchView."""

    def setUp(self):
        """Set up the test case."""
        self.url = "/netbox/api/plugins/diode/default-branch/"

        self.authorization_header = {"HTTP_AUTHORIZATION": "Bearer mocked_oauth_token"}
        self.diode_user = SimpleNamespace(
            user=get_diode_user(),
            token_scopes=["netbox:read", "netbox:write"],
            token_data={"scope": "netbox:read netbox:write"}
        )

        self.introspect_patcher = mock.patch.object(
            DiodeOAuth2Authentication,
            '_introspect_token',
            return_value=self.diode_user
        )
        self.introspect_patcher.start()

    def tearDown(self):
        """Clean up after tests."""
        self.introspect_patcher.stop()
        super().tearDown()

    def test_get_default_branch_unauthenticated(self):
        """Test that unauthenticated requests are rejected."""
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_get_default_branch_without_read_scope(self):
        """Test that requests without netbox:read scope are rejected."""
        # Mock user with only write scope
        user_without_read = SimpleNamespace(
            user=get_diode_user(),
            token_scopes=["netbox:write"],
            token_data={"scope": "netbox:write"}
        )

        with mock.patch.object(
            DiodeOAuth2Authentication,
            '_introspect_token',
            return_value=user_without_read
        ):
            response = self.client.get(self.url, **self.authorization_header)
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_get_default_branch_no_branching_plugin(self):
        """Test response when branching plugin is not installed."""
        # Create a setting without branch
        Setting.objects.create(diode_target="grpc://localhost:8080/diode")

        # Mock Branch as None (simulating plugin not installed)
        with mock.patch('netbox_diode_plugin.api.views.Branch', None):
            response = self.client.get(self.url, **self.authorization_header)

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertIn("branch", response.json())
            self.assertIsNone(response.json()["branch"])

    def test_get_default_branch_no_settings(self):
        """Test response when no settings exist."""
        # Ensure no settings exist
        Setting.objects.all().delete()

        response = self.client.get(self.url, **self.authorization_header)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("branch", response.json())
        self.assertIsNone(response.json()["branch"])

    def test_get_default_branch_settings_without_branch(self):
        """Test response when settings exist but branch is not set."""
        # Create a setting without branch
        Setting.objects.create(diode_target="grpc://localhost:8080/diode", branch_id=None)

        response = self.client.get(self.url, **self.authorization_header)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("branch", response.json())
        self.assertIsNone(response.json()["branch"])

    def _require_branching(self):
        if not apps.is_installed("netbox_branching"):
            self.skipTest("netbox_branching plugin not installed")
        from netbox_branching.models import Branch
        return Branch

    def _set_default_branch(self, branch_id):
        # A data migration creates the singleton Setting row; replace it.
        Setting.objects.all().delete()
        Setting.objects.create(diode_target="grpc://localhost:8080/diode", branch_id=branch_id)

    def test_get_default_branch_with_branching_plugin_and_branch_set(self):
        """Test that a default branch is reported with its schema id, name and status."""
        Branch = self._require_branching()
        branch = Branch.objects.create(name="default-branch")
        self._set_default_branch(branch.id)

        response = self.client.get(self.url, **self.authorization_header)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json()["branch"],
            {"id": branch.schema_id, "name": "default-branch", "status": branch.status},
        )

    def test_get_default_branch_not_ready(self):
        """Test that a default branch which is not ready is reported with its status."""
        Branch = self._require_branching()
        branch = Branch.objects.create(name="merged-branch")
        Branch.objects.filter(pk=branch.pk).update(status="merged")
        self._set_default_branch(branch.id)

        response = self.client.get(self.url, **self.authorization_header)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["branch"]["id"], branch.schema_id)
        self.assertEqual(response.json()["branch"]["status"], "merged")

    def test_get_default_branch_deleted(self):
        """Test that a deleted default branch is reported as missing, not as no branch."""
        Branch = self._require_branching()
        branch = Branch.objects.create(name="deleted-branch")
        self._set_default_branch(branch.id)
        Branch.objects.filter(pk=branch.pk).delete()

        response = self.client.get(self.url, **self.authorization_header)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["branch"], {"id": None, "name": None, "status": "missing"})

    def test_get_default_branch_lookup_error(self):
        """Test that an unexpected error is not reported as no branch, which callers read as main."""
        Branch = self._require_branching()
        self._set_default_branch(1)
        self.client.raise_request_exception = False

        with mock.patch.object(Branch.objects, "get", side_effect=RuntimeError("database error")):
            response = self.client.get(self.url, **self.authorization_header)

        self.assertEqual(response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)

    def test_get_default_branch_with_valid_authentication(self):
        """Test that authenticated requests with proper scope are successful."""
        response = self.client.get(self.url, **self.authorization_header)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("branch", response.json())
        # Response structure is correct even if branch is None
        self.assertIsInstance(response.json(), dict)
