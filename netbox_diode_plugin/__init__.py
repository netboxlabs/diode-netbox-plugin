#!/usr/bin/env python
# Copyright 2025 NetBox Labs, Inc.
"""Diode NetBox Plugin."""

from netbox.plugins import PluginConfig

from .version import version_semver


class NetBoxDiodePluginConfig(PluginConfig):
    """NetBox Diode plugin configuration."""

    name = "netbox_diode_plugin"
    verbose_name = "NetBox Labs, Diode Plugin"
    description = "Diode plugin for NetBox."
    version = version_semver()
    base_url = "diode"
    min_version = "4.4.10"
    max_version = "4.7.99"
    middleware = [
        "netbox_diode_plugin.api.profile.DiodeProfileMiddleware",
        "netbox_diode_plugin.api.customfield_version.CustomFieldVersionMiddleware",
    ]
    default_settings = {
        # Default Diode gRPC target for communication with Diode server
        "diode_target": "grpc://localhost:8080/diode",

        # Default username associated with changes applied via plugin
        "diode_username": "diode",

        # client_id and client_secret for communication with Diode server.
        # By default, the secret is read from a file /run/secrets/netbox_to_diode
        # but may be specified directly as a string in netbox_to_diode_client_secret
        "netbox_to_diode_client_id": "netbox-to-diode",
        "netbox_to_diode_client_secret": None,
        "secrets_path": "/run/secrets/",
        "netbox_to_diode_client_secret_name": "netbox_to_diode",
        "diode_max_auth_retries": 3,

        # List of audiences to require for the diode-to-netbox token.
        # If empty, no audience is required.
        "required_token_audience": [],

        # TTL in seconds for caching find_existing_object results in Redis.
        # Cached entries are auto-invalidated when this plugin's apply path
        # updates the same PK; the TTL bounds staleness for external
        # mutations (UI edits, direct API writes, other tools). Set to 0 to
        # disable caching.
        "find_obj_cache_ttl": 30,

        # Override the displayed Diode target URL without affecting internal
        # communication (e.g. to show the external ingress address).
        "diode_target_display": None,

        # Per-write side-effect bypasses applied during /bulk-plan-apply
        # (and the per-changeset apply path it shares with the legacy
        # /apply-change-set endpoint). Both default to False; enabling
        # either trades NetBox-side correctness for ingest throughput
        # and requires a worker restart to take effect.
        #
        # apply_bypass_counter_updates: skip the per-write parent counter
        # UPDATE (Device.interface_count, DeviceType.device_count, ...).
        # Counters drift; reconcile via utilities.counters.update_counts.
        #
        # apply_bypass_change_logging: skip the per-write ObjectChange
        # row + post_save/m2m_changed signal handler chain. CREATE/UPDATE
        # made via diode apply do not appear in the NetBox audit log;
        # provenance lives in the diode-side ChangeSet rows.
        #
        # apply_bypass_search_indexing: skip the per-write CachedValue
        # INSERTs that back NetBox's global search index. NetBox has no
        # built-in periodic reindex, so deployments enabling this must
        # schedule `manage.py reindex` (or a system_job) to keep the
        # search box current.
        #
        # apply_bypass_customfield_query_cache: install a process-level
        # cache for CustomField.objects.get_for_model. NetBox's built-in
        # cache is request-scoped, and before NetBox 4.6.8 (#22877) it
        # also missed for models with no custom fields, so under load
        # every instance.clean()/save() re-queried extras_customfield.
        # Invalidated with the plugin's other custom field caches: at
        # once in the process that saved a CustomField, and in every
        # other worker on its next plugin API request
        # (api/customfield_version.py).
        #
        # apply_buffer_change_logging: keep the audit trail intact but
        # cut the per-save change-logging cost. During apply,
        # ObjectChange serialisation skips the per-m2m-relation SELECTs
        # that dominate `to_objectchange` (one query per m2m field on
        # every save), and the rows are collected in an in-memory
        # buffer instead of being written one at a time. On successful
        # commit the buffer is flushed as a single `bulk_create`, with
        # all objects' m2m relations resolved in one query per relation,
        # and `post_save` is re-emitted so receivers connected to
        # `post_save(ObjectChange)` still fire. The flush runs inline at
        # commit, so the audit log stays immediately consistent.
        # Mutually exclusive in intent with `apply_bypass_change_logging`
        # - if both are enabled, bypass wins (no rows produced at all).
        #
        # apply_buffer_counter_updates: keep counters exact but stop
        # holding the parent row lock for the whole apply. Deltas
        # accumulate in memory and flush as one CASE UPDATE per counter
        # just before COMMIT, inside the same transaction, so unlike the
        # bypass this cannot drift. If both counter flags are enabled,
        # bypass wins (no counter update at all).
        "apply_bypass_counter_updates": False,
        "apply_bypass_change_logging": False,
        "apply_bypass_search_indexing": False,
        "apply_bypass_customfield_query_cache": False,
        "apply_buffer_change_logging": False,
        "apply_buffer_counter_updates": False,

        # plan_combine_relation_reads: when planning, read an existing row
        # with fewer queries. Parent ids are taken from the row's own columns
        # instead of loading each parent, and all its many-to-many ids (tags
        # included) come in one query instead of one per relation. The
        # planned result is the same; on a re-sent interface the read drops
        # from five queries to one. Relations to content types, and reverse
        # or generic relations, are read as before. On by default; set it to
        # False to go back to the previous read.
        "plan_combine_relation_reads": True,

        # Per-entity retry on Postgres deadlock (SQLSTATE 40P01) during
        # the apply phase of /bulk-plan-apply. Cross-batch concurrent
        # writes for shared-lookup unique indexes (dcim_site_slug_key,
        # dcim_devicerole_name, ...) occasionally deadlock under load;
        # the deadlocked transaction is killed by Postgres and the
        # entity would otherwise fail. Setting >0 retries the apply
        # with small jittered backoff. Set to 0 to disable retries.
        "apply_deadlock_max_retries": 2,

        # device_config_handler: dotted path of the callable, provided by a
        # config store plugin, that stores the configs device-configs/
        # receives. Unset, the endpoint answers no_handler and stores nothing.
        # Set it only where that plugin is installed.
        "device_config_handler": None,
    }

    def ready(self):
        """Connect the service-user permission provisioning signals."""
        super().ready()
        from django.contrib.contenttypes.models import ContentType
        from django.db.models.signals import post_migrate, post_save

        from .provisioning import (
            extend_view_permission_for_new_type,
            provision_diode_permissions,
        )
        post_migrate.connect(
            provision_diode_permissions,
            sender=self,
            dispatch_uid="netbox_diode_plugin.provision_diode_permissions",
        )
        # ContentType rows (and thus ObjectTypes) are created lazily on
        # first reference; keep the view grant complete as they appear.
        # ObjectType is a proxy of ContentType and Django signals fire with
        # the class the save went through, so connect both senders.
        from core.models import ObjectType
        post_save.connect(
            extend_view_permission_for_new_type,
            sender=ContentType,
            dispatch_uid="netbox_diode_plugin.extend_view_permission_ct",
        )
        post_save.connect(
            extend_view_permission_for_new_type,
            sender=ObjectType,
            dispatch_uid="netbox_diode_plugin.extend_view_permission_ot",
        )


config = NetBoxDiodePluginConfig
