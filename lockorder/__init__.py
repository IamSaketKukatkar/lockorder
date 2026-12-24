"""lockorder: find potential deadlocks (lock-order inversions) from one normal run."""

from __future__ import annotations

__version__ = "0.1.0"

from .detector import Detector, Finding  # noqa: E402
from .wrappers import get_detector, install, installed, set_class, uninstall  # noqa: E402

__all__ = [
    "Detector",
    "Finding",
    "__version__",
    "get_detector",
    "install",
    "installed",
    "set_class",
    "uninstall",
]
