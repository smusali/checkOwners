"""Publish brand assets and the command schema with the documentation site."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from mkdocs.config.defaults import MkDocsConfig

_ROOT = Path(__file__).resolve().parents[1]
_SCHEMA = _ROOT / "schemas" / "commands.schema.json"
_BRAND = _ROOT / "assets" / "brand"
_BRAND_CSS = """
[data-md-color-primary="custom"] {
  --md-primary-fg-color: #06443f;
  --md-primary-fg-color--light: #0a6b63;
  --md-primary-fg-color--dark: #04332f;
}
[data-md-color-accent="custom"] {
  --md-accent-fg-color: #619d60;
}
""".strip()
_FALLBACK_SITE = "https://smusali.dev/checkOwners/latest/"


class SiteConfig(Protocol):
    site_dir: str
    site_url: str | None


class Page(Protocol):
    canonical_url: str | None
    url: str


class GeneratedFile(Protocol):
    """MkDocs file object created by the docs build."""


class Files(Protocol):
    def append(self, generated: GeneratedFile) -> None:
        """Add one generated file to the MkDocs file set."""


def on_files(files: Files, config: MkDocsConfig) -> Files:
    """Add the public brand files and docs stylesheet to the MkDocs file set."""
    from mkdocs.structure.files import File  # noqa: PLC0415

    for path in sorted(_BRAND.iterdir()):
        if path.name == "README.md" or not path.is_file():
            continue
        files.append(
            File.generated(
                config,
                f"assets/brand/{path.name}",
                abs_src_path=str(path),
            )
        )
    files.append(File.generated(config, "assets/brand/brand.css", content=_BRAND_CSS))
    return files


def on_post_page(output: str, page: Page, config: SiteConfig) -> str:
    """Add brand icons and social metadata to one rendered page."""
    if "</head>" not in output or "apple-touch-icon" in output:
        return output
    prefix = "../" * page.url.count("/")
    image = f"{_page_base(page, config)}assets/brand/social-color-1200x630.png"
    head = (
        f'<link rel="apple-touch-icon" href="{prefix}assets/brand/icon-color-180.png">\n'
        f'<link rel="manifest" href="{prefix}assets/brand/site.webmanifest">\n'
        '<meta property="og:type" content="website">\n'
        '<meta property="og:title" content="checkOwners">\n'
        '<meta property="og:description" content="Keep CODEOWNERS aligned with reality.">\n'
        f'<meta property="og:image" content="{image}">\n'
        '<meta property="og:image:width" content="1200">\n'
        '<meta property="og:image:height" content="630">\n'
        '<meta name="twitter:card" content="summary_large_image">\n'
        '<meta name="twitter:title" content="checkOwners">\n'
        '<meta name="twitter:description" content="Keep CODEOWNERS aligned with reality.">\n'
        f'<meta name="twitter:image" content="{image}">\n'
    )
    return output.replace("</head>", f"{head}</head>", 1)


def on_post_build(config: SiteConfig) -> None:
    """Write `schemas/commands.schema.json` under `config.site_dir`."""
    destination = Path(config.site_dir) / "schemas" / _SCHEMA.name
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(_SCHEMA, destination)


def _page_base(page: Page, config: SiteConfig) -> str:
    canonical = page.canonical_url
    if canonical:
        page_url = page.url or ""
        if page_url and canonical.endswith(page_url):
            base = canonical[: -len(page_url)]
        elif canonical.endswith("/"):
            base = canonical
        else:
            base = f"{canonical.rsplit('/', 1)[0]}/"
    else:
        site = (config.site_url or _FALLBACK_SITE).rstrip("/") + "/"
        base = f"{site}latest/" if site.endswith("/checkOwners/") else site
    if base.rstrip("/").endswith("/checkOwners"):
        return f"{base.rstrip('/')}/latest/"
    return base
