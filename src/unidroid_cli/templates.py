"""Submission templates: one starter folder per brain, copied by `udcli submission init`."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

# Where template repos live. A git URL prefix or a local folder that holds the template folders.
SOURCE_ENV = "UNIDROID_TEMPLATES_URL"
DEFAULT_SOURCE = "https://github.com/Unidroid-AI"

# Names that must exist in every template, so `udcli submission check` works once weights are added.
REQUIRED = ("agent.yaml", "brain", "README.md")
SKIP = {".git", "__pycache__", ".pytest_cache"}


class TemplateError(Exception):
    pass


@dataclass(frozen=True)
class Template:
    brain_id: str  # the brain id registered in the backend
    name: str  # folder / repo name: unidroid-template-<short brain name>
    tag: str  # pinned release


TEMPLATES: dict[str, Template] = {
    t.brain_id: t
    for t in (
        Template("pi0.5-v0", "unidroid-template-pi05", "main"),
        Template("gr00t-n17-v0", "unidroid-template-groot17", "main"),
        Template("flux3-action-v0", "unidroid-template-flux", "main"),
    )
}


def get(brain_id: str) -> Template:
    try:
        return TEMPLATES[brain_id]
    except KeyError:
        raise TemplateError(f"no template for brain {brain_id!r}; known brains: {', '.join(sorted(TEMPLATES))}") from None


def problems(folder: Path) -> list[str]:
    """What is missing from a template folder."""
    return [f"{folder.name} has no {name}" for name in REQUIRED if not (folder / name).exists()]


def _copy(src: Path, dest: Path) -> None:
    shutil.copytree(src, dest, ignore=lambda _d, names: [n for n in names if n in SKIP])


def create(brain_id: str, dest: Path, source: str | None = None) -> Template:
    """Copy the brain's template into ``dest`` (must not exist). ``source`` is a git URL prefix or a local folder."""
    template = get(brain_id)
    source = source or os.environ.get(SOURCE_ENV) or DEFAULT_SOURCE
    if dest.exists():
        raise TemplateError(f"{dest} already exists")
    local = Path(source) / template.name
    if local.is_dir():
        found = problems(local)
        if found:
            raise TemplateError("; ".join(found))
        _copy(local, dest)
        return template
    url = f"{source.rstrip('/')}/{template.name}.git"
    with tempfile.TemporaryDirectory() as tmp:
        clone = Path(tmp) / template.name
        result = subprocess.run(["git", "clone", "--depth", "1", "--branch", template.tag, url, str(clone)],
                                capture_output=True, text=True)
        if result.returncode:
            raise TemplateError(f"git clone {url} failed: {result.stderr.strip()}")
        found = problems(clone)
        if found:
            raise TemplateError("; ".join(found))
        _copy(clone, dest)
    return template
