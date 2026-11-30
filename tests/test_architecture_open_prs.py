"""The open-PR overlay must name real components and still render.

The picture itself is a dated snapshot and is not compared with the committed
SVG, because it goes stale whenever a PR merges.
"""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


def load_script() -> ModuleType:
    """Import the renderer the way the script runs, with scripts/ on the path."""
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec = importlib.util.spec_from_file_location(
            "render_architecture_open_prs", SCRIPTS / "render_architecture_open_prs.py"
        )
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(SCRIPTS))
    return module


script = load_script()


def test_overlay_names_real_components_and_renders() -> None:
    doc = script.base.load()
    overlay = script.load_overlay(doc)
    svg = script.render(doc, overlay)
    assert svg.startswith("<svg")
    for row in overlay["prs"]:
        assert f"#{row['pr']}" in svg


def test_unknown_component_is_rejected(tmp_path: Path) -> None:
    doc = script.base.load()
    bad = tmp_path / "overlay.yaml"
    bad.write_text(
        "items:\n  nope: [{kind: open, pr: 1, text: x}]\nprs: [{pr: 1}]\n",
        encoding="utf-8",
    )
    with pytest.raises(script.OverlayError):
        script.load_overlay(doc, bad)
