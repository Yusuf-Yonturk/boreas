"""Route GPU requests to the selected backend."""
from __future__ import annotations

import os

_instance = None
_config_backend: str | None = None


def set_config_backend(value: str | None) -> None:
    global _config_backend
    _config_backend = value


def get():
    global _instance
    if not selected():
        reset()
        return None
    if _instance is None:
        from .gpu_cardwire import Client
        _instance = Client()
    return _instance


def reset(release=True):
    """Release cardwire's policy when changing backends, then discard the client."""
    global _instance
    if _instance is not None:
        _instance.close(strict=release)
        _instance = None


def backend():
    env = os.environ.get("BOREAS_GPU_BACKEND")
    # Old systemd overrides select the official service.
    if env == "ebpf":
        return "cardwire"
    value = env if env is not None else _config_backend
    # "pci": opt-in Eco by removing the dGPU from the PCI bus (gpu.set_eco_pci), no engine client.
    return value if value in ("firmware", "cardwire", "pci") else "firmware"


def selected():
    return backend() == "cardwire"
