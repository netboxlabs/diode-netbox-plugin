#!/usr/bin/env python
# Copyright 2026 NetBox Labs, Inc.
"""
Diode NetBox Plugin - deliver a device's captured configuration to a config store.

A Diode ``Device`` entity can carry ``config`` (``DeviceConfig``: startup, running,
candidate, metadata). NetBox has no field for it, so it is not reconciled. The
reconciler sends it to the ``device-configs/`` endpoint instead, which finds the
device the entity matches and calls the config store handler::

    handler(device, running=bytes | None, startup=bytes | None,
            candidate=bytes | None, metadata=dict)

The handler's return value decides the status the endpoint reports:

- ``None``: the store took nothing (``skipped``).
- an object with a ``created`` bool: ``stored`` when True, ``unchanged`` when False.
- anything else, ``False`` included: ``stored``. Return ``None`` to report that
  nothing was stored.

The handler is the ``device_config_handler`` plugin setting: the dotted path of a
callable that a config store plugin provides. Unset, the endpoint stores nothing.
The endpoint never creates or changes NetBox objects.
"""

import base64
import binascii
import copy
import gzip
import io
import logging
import zlib
from collections.abc import Callable
from dataclasses import dataclass

from dcim.models import Device
from django.db import transaction
from django.utils.module_loading import import_string
from netbox.plugins import get_plugin_config
from rest_framework import serializers

from .canonical import canonicalize_entity
from .common import ChangeSetException
from .plugin_utils import apply_format_transformations
from .supported_models import extract_supported_models
from .transformer import transform_proto_json

logger = logging.getLogger(__name__)

DEVICE_OBJECT_TYPE = "dcim.device"
CONFIG_KEY = "config"
BLOB_FIELDS = ("startup", "running", "candidate")

# A request's ``config_encoding``: blobs are sent as is, or gzip-compressed so
# that large configs fit under NetBox's request body limit.
ENCODING_IDENTITY = "identity"
ENCODING_GZIP = "gzip"
CONFIG_ENCODINGS = (ENCODING_IDENTITY, ENCODING_GZIP)
# Largest blob accepted after decompression; guards against a gzip bomb.
MAX_CONFIG_BYTES = 16 * 1024 * 1024


# Delivery statuses, one for each entity.
STATUS_STORED = "stored"  # the store recorded a new revision
STATUS_UNCHANGED = "unchanged"  # the store already had this config
STATUS_SKIPPED = "skipped"  # the store took nothing (for example, empty or too large)
STATUS_DEVICE_NOT_FOUND = "device_not_found"  # no existing device matches the entity
STATUS_NO_HANDLER = "no_handler"  # no config store is installed or configured
STATUS_ERROR = "error"


class InvalidDeviceConfig(ValueError):
    """The entity's ``config`` cannot be decoded."""


@dataclass
class Delivery:
    """The result of delivering one device config."""

    status: str
    device_id: int | None = None
    detail: str | None = None

    def to_dict(self) -> dict:
        """Serialise for the API response, without empty fields."""
        out = {"status": self.status}
        if self.device_id is not None:
            out["device_id"] = self.device_id
        if self.detail:
            out["detail"] = self.detail
        return out


def resolve_handler() -> Callable | None:
    """
    Return the config store handler, or None when there is none.

    The handler is the ``device_config_handler`` setting. A handler that cannot
    be imported is logged and treated as absent.
    """
    path = get_plugin_config("netbox_diode_plugin", "device_config_handler")
    if not path:
        return None
    try:
        return import_string(path)
    except ImportError:
        logger.exception("device config handler %r cannot be imported", path)
        return None


def extract_device_config(entity_data: dict, encoding: str = ENCODING_IDENTITY) -> dict | None:
    """
    Remove ``config`` from a device entity and return it decoded.

    Proto JSON encodes ``bytes`` as standard base64; with the gzip encoding each
    blob is also gzip-compressed. Returns None when the entity has no config or
    no blob is set. Raises InvalidDeviceConfig for a blob that cannot be decoded
    or is larger than MAX_CONFIG_BYTES.
    """
    raw = entity_data.pop(CONFIG_KEY, None)
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise InvalidDeviceConfig(f"{CONFIG_KEY} must be an object")
    out = {}
    for field in BLOB_FIELDS:
        value = raw.get(field)
        if not value:
            out[field] = None
            continue
        if not isinstance(value, str):
            raise InvalidDeviceConfig(f"{CONFIG_KEY}.{field} must be a base64 string")
        try:
            blob = base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError) as e:
            raise InvalidDeviceConfig(f"{CONFIG_KEY}.{field} is not valid base64") from e
        if encoding == ENCODING_GZIP:
            blob = _gunzip(blob, field)
        if len(blob) > MAX_CONFIG_BYTES:
            raise InvalidDeviceConfig(f"{CONFIG_KEY}.{field} is larger than {MAX_CONFIG_BYTES} bytes")
        out[field] = blob or None
    metadata = raw.get("metadata")
    out["metadata"] = metadata if isinstance(metadata, dict) else {}
    if not any(out[field] for field in BLOB_FIELDS):
        return None
    return out


def _gunzip(blob: bytes, field: str) -> bytes:
    """Decompress a blob, reading at most one byte past MAX_CONFIG_BYTES."""
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(blob)) as f:
            out = f.read(MAX_CONFIG_BYTES + 1)
    except (OSError, EOFError, zlib.error) as e:
        raise InvalidDeviceConfig(f"{CONFIG_KEY}.{field} is not valid gzip") from e
    if len(out) > MAX_CONFIG_BYTES:
        raise InvalidDeviceConfig(f"{CONFIG_KEY}.{field} is larger than {MAX_CONFIG_BYTES} bytes")
    return out


def find_device(entity_data: dict) -> Device | None:
    """
    Return the existing device that a device entity matches, or None.

    This runs the same transform and match as a plan, and nothing else: it
    creates and changes nothing. The output does not mark which node is the
    entity itself: it also holds nested devices (a virtual chassis master, the
    device of a primary IP's interface) and deferred steps of any of them,
    which point at their own device. So the device is found by identity: the
    one matched device whose name is the entity's name. With no name, or more
    than one such device, it is None: a config is never stored on a guess.
    """
    name = _canonical_name(entity_data.get("name"))
    if not name:
        return None
    nodes = transform_proto_json(
        copy.deepcopy(entity_data), DEVICE_OBJECT_TYPE, extract_supported_models()
    )
    matched = {
        node["_instance"].pk: node["_instance"]
        for node in nodes
        if node["_object_type"] == DEVICE_OBJECT_TYPE
        and isinstance(node.get("_instance"), Device)
        and (node["_instance"].name or "").casefold() == name.casefold()
    }
    if len(matched) != 1:
        return None
    return next(iter(matched.values()))


def _canonical_name(name) -> str | None:
    """Return the name in the form the transformer matches it in."""
    if not isinstance(name, str):
        return None
    data = {"name": name}
    apply_format_transformations(data, DEVICE_OBJECT_TYPE)
    canonicalize_entity(data, DEVICE_OBJECT_TYPE)
    return data["name"]


def deliver(handler: Callable, entity_data: dict, encoding: str = ENCODING_IDENTITY) -> Delivery:
    """Find the entity's device and hand its config to the handler."""
    try:
        config = extract_device_config(entity_data, encoding)
    except InvalidDeviceConfig as e:
        return Delivery(STATUS_ERROR, detail=str(e))
    if config is None:
        return Delivery(STATUS_SKIPPED, detail="no config")

    try:
        # A savepoint, so a database error here does not end the batch.
        with transaction.atomic():
            device = find_device(entity_data)
    except (ChangeSetException, serializers.ValidationError) as e:
        return Delivery(STATUS_ERROR, detail=f"device match failed: {e}")
    except Exception:  # one bad entity must not fail the batch
        # The log keeps the exception for operators. The caller gets a stable
        # code, never internal detail, as in bulk-plan-apply.
        logger.exception("device match failed")
        return Delivery(STATUS_ERROR, detail="device match failed: internal error")
    if device is None:
        return Delivery(STATUS_DEVICE_NOT_FOUND)

    try:
        # One savepoint for each device: a failed store does not end the batch.
        with transaction.atomic():
            result = handler(
                device,
                running=config["running"],
                startup=config["startup"],
                candidate=config["candidate"],
                metadata=config["metadata"],
            )
    except Exception:  # a store failure is reported, never raised
        logger.exception("device config handler failed for device %s", device.pk)
        return Delivery(STATUS_ERROR, device_id=device.pk, detail="config store failed: internal error")

    if result is None:
        return Delivery(STATUS_SKIPPED, device_id=device.pk)
    created = getattr(result, "created", True)
    return Delivery(STATUS_STORED if created else STATUS_UNCHANGED, device_id=device.pk)
