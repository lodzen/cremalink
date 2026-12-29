"""
Cremalink: A Python library for interacting with De'Longhi coffee machines.

This top-level package exposes the primary user-facing classes and functions
for easy access, including the main `Client`, the `Device` model, and factory
functions for creating device instances.
"""

from importlib.metadata import PackageNotFoundError, version

from cremalink import ecam
from cremalink.clients.auth import authenticate_cloud
from cremalink.clients.cloud import Client
from cremalink.devices import device_map
from cremalink.domain import (
    Device,
    create_cloud_device,
    create_local_device,
    detect_model_id,
)
from cremalink.local_server import LocalServer
from cremalink.local_server_app import (
    DEFAULT_PORT,
    EmbeddedLocalServer,
    ServerSettings,
    create_app,
)
from cremalink.local_server_app.logging import log_event

__all__ = [
    "DEFAULT_PORT",
    "Client",
    "Device",
    "EmbeddedLocalServer",
    "LocalServer",
    "ServerSettings",
    "authenticate_cloud",
    "create_app",
    "create_cloud_device",
    "create_local_device",
    "detect_model_id",
    "device_map",
    "ecam",
    "log_event",
]


def _package_version() -> str:
    try:
        # Retrieve the package version from installed metadata.
        return version("cremalink-lodzen")
    except PackageNotFoundError:
        # If the package is not installed (e.g., running from source),
        # fall back to a default version.
        return "0.0.0"


__version__ = _package_version()
