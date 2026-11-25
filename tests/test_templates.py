"""Submission templates: the registry, `submission init`, and the real template folders next to this repo."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner
from unidroid_cli import templates
from unidroid_cli.cli import app

ROOT = Path(__file__).resolve().parents[2]


def fake_source(tmp_path: Path) -> Path:
    for t in templates.TEMPLATES.values():
        folder = tmp_path / "src" / t.name
        (folder / "brain").mkdir(parents=True)
        (folder / "agent.yaml").write_text("entry: policy:Brain\n", encoding="utf-8")
        (folder / "README.md").write_text(t.name, encoding="utf-8")
    return tmp_path / "src"


def test_template_names_follow_the_scheme():
    for brain_id, t in templates.TEMPLATES.items():
        assert t.brain_id == brain_id
        assert t.name.startswith("unidroid-template-") and "." not in t.name


def test_init_copies_the_brain_template(tmp_path: Path):
    dest = tmp_path / "mine"
    result = CliRunner().invoke(app, ["submission", "init", "--brain", "pi0.5-v0", "--path", str(dest),
                                      "--source", str(fake_source(tmp_path))])
    assert result.exit_code == 0, result.output
    assert (dest / "README.md").read_text(encoding="utf-8") == "unidroid-template-pi05"


def test_init_refuses_unknown_brain_and_existing_folder(tmp_path: Path):
    source = str(fake_source(tmp_path))
    bad = CliRunner().invoke(app, ["submission", "init", "--brain", "nope", "--path", str(tmp_path / "a"),
                                   "--source", source])
    assert bad.exit_code == 1
    (tmp_path / "b").mkdir()
    taken = CliRunner().invoke(app, ["submission", "init", "--brain", "pi0.5-v0", "--path", str(tmp_path / "b"),
                                     "--source", source])
    assert taken.exit_code == 1


@pytest.mark.parametrize("template", list(templates.TEMPLATES.values()), ids=lambda t: t.name)
def test_real_templates_are_complete(template):
    folder = ROOT / template.name
    if not folder.is_dir():
        pytest.skip(f"{template.name} is not checked out next to unidroid-cli")
    assert templates.problems(folder) == []
    assert (folder / "tests").is_dir()
