"""Check modules. Each module in this package is imported at startup, and its Check subclasses go in REGISTRY."""
import importlib
import pkgutil

from transect.checks.base import Check


def _discover() -> dict[str, type[Check]]:
    """Import every module in this package and collect the Check subclasses they define.

    Returns:
        Each check's name mapped to its class.
    """
    for m in pkgutil.iter_modules(__path__):
        if m.name != "base":
            importlib.import_module(f"{__name__}.{m.name}")
    return {cls.name: cls for cls in Check.__subclasses__()}

REGISTRY = _discover()