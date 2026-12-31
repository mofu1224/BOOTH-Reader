"""HTML helpers shared by every module that reads a BOOTH page."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, cast

from .errors import BoothLayoutChangedError, BoothPrerequisiteError


def html_parser() -> Any:
    """Return the ``BeautifulSoup`` class, or name the missing prerequisite.

    Callers that go on to use the network call this first, so a broken install
    is reported before any request is sent.
    """
    try:
        from bs4 import BeautifulSoup
    except ImportError as e:
        raise BoothPrerequisiteError(
            "beautifulsoup4 (HTML parser)",
            "Run `start.bat --repair` to restore bundled dependencies.",
        ) from e
    return BeautifulSoup


def parse_document(html: str, empty_message: str) -> Any:
    """Parse ``html``; a blank body is reported as a layout change."""
    parser = html_parser()
    if not html or not html.strip():
        raise BoothLayoutChangedError(empty_message)
    return parser(html, "html.parser")


def node_text(node: Any) -> str:
    return node.get_text(" ", strip=True) if node is not None else ""


def node_attr(node: Any, name: str) -> str:
    """Read a BeautifulSoup attribute as ``str``.

    ``bs4`` returns a list for multi-valued attributes (e.g. ``class``) and
    ``None`` when absent, so every read has to be coerced.
    """
    if node is None:
        return ""
    value = node.get(name)
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return " ".join(str(part) for part in cast("Iterable[Any]", value))
    return str(value)
