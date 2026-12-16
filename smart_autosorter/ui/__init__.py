"""User interface package for the application.

Contains the application GUI logic, windows, and component views.
"""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from smart_autosorter.ui.heading import Heading, SemanticHeading, create_heading

__all__ = ["Heading", "SemanticHeading", "create_heading"]

_LAZY_HEADING_EXPORTS = frozenset(__all__)


def __getattr__(name: str) -> Any:
    """Lazily resolve deferred UI heading exports via PEP 562."""
    if name in _LAZY_HEADING_EXPORTS:
        from smart_autosorter.ui import heading as _heading

        return getattr(_heading, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
