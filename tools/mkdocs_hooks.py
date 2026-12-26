"""Copy the command schema into the built documentation site."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Protocol

_ROOT = Path(__file__).resolve().parents[1]
_SCHEMA = _ROOT / "schemas" / "commands.schema.json"


class SiteConfig(Protocol):
    site_dir: str


def on_post_build(config: SiteConfig) -> None:
    """Write `schemas/commands.schema.json` under `config.site_dir`."""
    destination = Path(config.site_dir) / "schemas" / _SCHEMA.name
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(_SCHEMA, destination)
