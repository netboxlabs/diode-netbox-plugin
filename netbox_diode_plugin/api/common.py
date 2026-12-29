#!/usr/bin/env python
# Copyright 2025 NetBox Labs Inc
"""Diode NetBox Plugin - API - Common types and utilities."""

import datetime
import decimal
import logging
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from enum import Enum
from functools import lru_cache
from zoneinfo import ZoneInfo

import netaddr
from django.apps import apps
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models
from django.db.backends.postgresql.psycopg_any import NumericRange
from extras.models import CustomField
from netaddr.eui import EUI
from rest_framework import status

from . import customfield_version
from .supported_models import extract_supported_models

logger = logging.getLogger("netbox.diode_data")

NON_FIELD_ERRORS = "__all__"

# Types resolved against existing rows only; never created (or updated) via
# ingest. A reference to one that has no match becomes a per-entity deviation,
# not a CREATE. (users.user is exposed only as a match-only reference target;
# auto-minting Django auth users from ingest data is a privilege/security risk.)
# Shared contract between the transformer (plan path) and applier (direct-apply
# path); lives here so neither layer owns the other's constant.
MATCH_ONLY_TYPES = frozenset({"users.user"})

# Types whose NetBox serializer takes ``tags`` as tag slugs (a DRF
# SlugRelatedField) rather than the tag pks every other serializer accepts.
# Plans keep tags as pks, the same as for every other type, so the differ's tag
# merge and comparison stay uniform; the applier converts to slugs just before
# the serializer runs.
# On a config context, tags are not labels: they limit which devices get the
# context. The tag merge only adds tags, so a tag that an ingest adds changes
# which devices get the context until someone removes the tag in NetBox.
SLUG_TAG_TYPES = frozenset({"extras.configcontext"})


# Private node key carrying the member Devices that referenced a nested
# dcim.virtualchassis node, as a list of pks (or, for devices this batch is
# still creating, UnresolvedReferences that never resolve to one).
#
# It lives on the node rather than in the matcher because the rule it serves --
# "prefer the chassis this device already belongs to" -- cannot be decided from
# the VirtualChassis payload alone: that payload does not know the device. The
# device DOES know it at the point its own payload nests the reference, so the
# transformer pushes it down there (transformer._NESTED_CONTEXT) and
# matcher.VirtualChassisNameMatcher.resolve reads it back.
#
# The key is defined here so neither layer owns the other's constant, exactly
# as MATCH_ONLY_TYPES above. It is stripped before any change is emitted; see
# transformer.transform_proto_json.
VC_MEMBER_HINT = "_diode_vc_member_devices"


@lru_cache(maxsize=256)
def _get_custom_fields_for_model(model) -> tuple:
    """Cached wrapper for CustomField.objects.get_for_model()."""
    return tuple(CustomField.objects.get_for_model(model))


customfield_version.register(_get_custom_fields_for_model.cache_clear)

@dataclass
class UnresolvedReference:
    """unresolved reference to an object."""

    object_type: str
    uuid: str

    def __str__(self):
        """String representation of the unresolved reference."""
        return f"new_object:{self.object_type}:{self.uuid}"

    def __eq__(self, other):
        """Equality operator."""
        if not isinstance(other, UnresolvedReference):
            return False
        return self.object_type == other.object_type and self.uuid == other.uuid

    def __hash__(self):
        """Hash function."""
        return hash((self.object_type, self.uuid))

    def __lt__(self, other):
        """Less than operator."""
        if not isinstance(other, UnresolvedReference):
            return False
        return self.object_type < other.object_type or (self.object_type == other.object_type and self.uuid < other.uuid)


class ChangeType(Enum):
    """Change type enum."""

    CREATE = "create"
    UPDATE = "update"
    NOOP = "noop"


@dataclass
class Change:
    """A change to a model instance."""

    change_type: ChangeType
    object_type: str
    object_id: int | None = field(default=None)
    object_primary_value: str | None = field(default=None)
    ref_id: str | None = field(default=None)
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    before: dict | None = field(default=None)
    data: dict | None = field(default=None)
    new_refs: list[str] = field(default_factory=list)
    # Names of every tag the object holds once the change applies (the tags
    # in before and data), as {"ref", "name", "slug"} where ref is the value
    # as it appears in those lists: a tag primary key or a new_object ref.
    # Informational: None on models without tags, or when a ref does not
    # resolve. Not read back by the applier.
    tags_resolved: list[dict] | None = field(default=None)

    def to_dict(self) -> dict:
        """Convert the change to a dictionary."""
        d = {
            "id": self.id,
            "change_type": self.change_type.value,
            "object_type": self.object_type,
            "object_id": self.object_id,
            "ref_id": self.ref_id,
            "object_primary_value": self.object_primary_value,
            "before": self.before,
            "data": self.data,
            "new_refs": self.new_refs,
        }
        if self.tags_resolved is not None:
            d["tags_resolved"] = self.tags_resolved
        return d

    @classmethod
    def from_dict(cls, data: dict) -> "Change":
        """Build a Change from a request data dict."""
        change_type = data.get("change_type")
        if isinstance(change_type, str):
            try:
                change_type = ChangeType(change_type)
            except ValueError:
                pass
        return cls(
            change_type=change_type,
            object_type=data.get("object_type"),
            object_id=data.get("object_id"),
            ref_id=data.get("ref_id"),
            data=data.get("data"),
            before=data.get("before"),
            new_refs=data.get("new_refs", []),
        )


@dataclass
class ChangeSet:
    """A set of changes to a model instance."""

    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    changes: list[Change] = field(default_factory=list)
    branch: dict[str, str] | None = field(default=None)  # {"id": str, "name": str}
    warnings: dict | None = field(default=None)

    def to_dict(self) -> dict:
        """Convert the change set to a dictionary."""
        d = {
            "id": self.id,
            "changes": [change.to_dict() for change in self.changes],
            "branch": self.branch,
        }
        if self.warnings:
            d["warnings"] = self.warnings
        return d

    @classmethod
    def from_dict(cls, data: dict) -> "ChangeSet":
        """Build a ChangeSet from a request data dict."""
        return cls(
            id=data.get("id"),
            changes=[Change.from_dict(c) for c in data.get("changes", [])],
            branch=data.get("branch"),
            warnings=data.get("warnings"),
        )

    def validate(self) -> dict[str, list[str]]:
        """Validate basics of the change set data."""
        errors = defaultdict(dict)

        for change in self.changes:
            model = apps.get_model(change.object_type)

            # Validate the state the change produces: the prior state with the
            # change's data laid over it. The data must win, or an update is
            # validated against the values it replaces (and its custom_fields
            # against a before snapshot whose null values were stripped).
            change_data = {**(change.before or {}), **change.data}

            # Serializer-aliased wire names (e.g. a field exposed with
            # source=<model attr>) are not settable model attributes; rename
            # them to the backing model field before instantiating.
            supported = extract_supported_models().get(change.object_type, {})
            for wire_name, info in supported.get("fields", {}).items():
                source = info.get("source", wire_name)
                if source != wire_name and wire_name in change_data:
                    change_data[source] = change_data.pop(wire_name)

            excluded_relation_fields, rel_errors = self._validate_relations(change_data, model)
            if rel_errors:
                errors[change.object_type] = rel_errors

            try:
                custom_fields = change_data.pop('custom_fields', None)
                if custom_fields:
                    self._validate_custom_fields(custom_fields, model)

                instance = model(**change_data)
                instance.clean_fields(exclude=excluded_relation_fields)
            except ValidationError as e:
                errors[change.object_type].update(_error_dict(e))
            except (TypeError, AttributeError) as e:
                # a key with no settable model attribute reached the
                # constructor — report it instead of crashing the plan path
                errors[change.object_type].update({NON_FIELD_ERRORS: [str(e)]})

        return errors or None

    def _validate_custom_fields(self, data: dict, model: models.Model) -> None:
        custom_fields = {
            cf.name: cf for cf in _get_custom_fields_for_model(model)
        }

        unknown_errors = []
        for field_name, value in data.items():
            if field_name not in custom_fields:
                unknown_errors.append(f"Unknown field name '{field_name}' in custom field data.")
                continue
        if unknown_errors:
            raise ValidationError({
                "custom_fields": unknown_errors
            })

        # A required field is unset when it is absent or holds an empty value,
        # the same values NetBox's CustomField.validate() rejects. Planned
        # update data names every custom field (unset ones default to null),
        # so checking the key alone would let an empty required field through.
        req_errors = []
        for field_name, cf in custom_fields.items():
            if cf.required and data.get(field_name) in (None, ""):
                req_errors.append(f"Custom field '{field_name}' is required.")
        if req_errors:
            raise ValidationError({
                "custom_fields": req_errors
            })

    def _validate_relations(self, change_data: dict, model: models.Model) -> tuple[list[str], dict]:
        # check that there is some value for every required
        # reference field, but don't validate the actual reference.
        # the fields are removed from the change_data so that other
        # fields can be validated by instantiating the model.
        excluded_relation_fields = []
        rel_errors = defaultdict(list)
        for f in model._meta.get_fields():
            if isinstance(f, GenericRelation | GenericForeignKey):
                excluded_relation_fields.append(f.name)
                continue
            if not f.is_relation:
                continue
            field_name = f.name
            excluded_relation_fields.append(field_name)

            if hasattr(f, "related_model") and f.related_model == ContentType:
                change_data.pop(field_name, None)
                base_field = field_name[:-5]
                excluded_relation_fields.append(base_field + "_id")
                value = change_data.pop(base_field + "_id", None)
            else:
                value = change_data.pop(field_name, None)

            if not f.null and not f.blank and not f.many_to_many:
                # this field is a required relation...
                if value is None:
                    rel_errors[f.name].append(f"Field {f.name} is required")
        return excluded_relation_fields, rel_errors


@dataclass
class ChangeSetResult:
    """A result of applying a change set."""

    id: str | None = field(default_factory=lambda: str(uuid.uuid4()))
    change_set: ChangeSet | None = field(default=None)
    errors: dict | None = field(default=None)
    # Things that happened which the caller would not infer from a 200. Absent
    # from the response unless there is one, so a clean apply is unchanged.
    warnings: list | None = field(default=None)

    def to_dict(self) -> dict:
        """Convert the result to a dictionary."""
        result = {
            "id": self.id,
            "errors": self.errors,
        }

        if self.warnings:
            result["warnings"] = self.warnings

        if self.change_set:
            result["change_set"] = self.change_set.to_dict()

        return result

    def get_status_code(self) -> int:
        """Get the status code for the result."""
        return status.HTTP_200_OK if not self.errors else status.HTTP_400_BAD_REQUEST


class ChangeSetException(Exception):
    """ChangeSetException is raised when an error occurs while generating or applying a change set."""

    def __init__(self, message, errors=None):
        """Initialize the exception."""
        super().__init__(message)
        self.message = message
        self.errors = errors or {}

    def __str__(self):
        """Return the string representation of the exception."""
        if self.errors:
            return f"{self.message}: {self.errors}"
        return self.message

def _error_dict(e: ValidationError) -> dict:
    """Convert a ValidationError to a dictionary."""
    if hasattr(e, "error_dict"):
        return e.error_dict
    return {
        "__all__": e.error_list
    }

@dataclass
class AutoSlug:
    """A class that marks an auto-generated slug."""

    field_name: str
    value: str

def error_from_validation_error(e, object_name):
    """Convert a from DRF ValidationError to a ChangeSetException."""
    errors = {}
    if e.detail:
        if isinstance(e.detail, dict):
            errors[object_name] = e.detail
        elif isinstance(e.detail, list | tuple):
            errors[object_name] = {
                NON_FIELD_ERRORS: e.detail
            }
        else:
            errors[object_name] = {
                NON_FIELD_ERRORS: [e.detail]
            }
    return ChangeSetException("validation error", errors=errors)

def _numeric_range_to_inclusive_pair(data):
    """
    Convert a NumericRange to an inclusive ``[lower, upper]`` pair.

    The bounds must be honoured rather than assumed. A range read back from
    Postgres is canonicalized to half-open ``[lower, upper)``, but a range
    constructed in Python keeps whatever bounds it was given, and NetBox's own
    model defaults use inclusive ones -- ``ipam.models.vlans.default_vid_ranges``
    returns ``NumericRange(1, 4094, bounds="[]")``. Treating that as half-open
    silently drops the top of the range, so a VLAN group created through Diode
    ended up permitting only 1-4093 and rejected VID 4094 for the lifetime of
    the group.

    Mirrors the same normalization in NetBox's ``VLANGroup.clean()``.

    Only discrete integer bounds can be shifted by one. ``NumericRange`` is an
    alias of psycopg's generic ``Range``, so date, datetime and decimal ranges
    match this branch too; those have no meaningful integer step, so their
    bounds are passed through untouched rather than raising on ``date - 1``.
    ``vid_ranges`` is currently NetBox's only range field, so nothing else
    reaches this. A date or datetime range field would need real date
    arithmetic here, and its exclusive bounds would be reported one step wide.
    """
    lower, upper = data.lower, data.upper
    if isinstance(lower, int) and not data.lower_inc:
        lower += 1
    if isinstance(upper, int) and not data.upper_inc:
        upper -= 1
    return [lower, upper]

def harmonize_formats(data):
    """Puts all data in a format that can be serialized and compared."""
    match data:
        case None:
            return None
        case str() | int() | float() | bool() | decimal.Decimal() | UnresolvedReference():
            return data
        case dict():
            return {k: harmonize_formats(v) if not k.startswith("_") else v for k, v in data.items()}
        case list() | tuple():
            return [harmonize_formats(v) for v in data]
        case datetime.datetime():
            return data.strftime("%Y-%m-%dT%H:%M:%SZ")
        case datetime.date():
            return data.strftime("%Y-%m-%d")
        case NumericRange():
            return _numeric_range_to_inclusive_pair(data)
        case netaddr.IPNetwork() | EUI() | ZoneInfo():
            return str(data)
        case _:
            logger.warning(f"Unknown type in harmonize_formats: {type(data)}")
            return data

def sort_ints_first(data):
  """Sort a mixed list of ints and other types, putting ints first."""
  return sorted(data, key=lambda x: (not isinstance(x, int), x))
