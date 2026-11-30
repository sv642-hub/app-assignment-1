"""Tests for scripts/image_tags.sh, which picks the image tags CI publishes."""

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 40


def _run(tmp_path, ref_type, ref_name, version="0.2.0"):
    """Run the script against a pyproject.toml declaring `version`."""
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(f'[project]\nname = "x"\nversion = "{version}"\n')
    return subprocess.run(
        [
            "bash",
            str(ROOT / "scripts/image_tags.sh"),
            ref_type,
            ref_name,
            SHA,
            str(pyproject),
        ],
        capture_output=True,
        text=True,
    )


def test_matching_release_tag_gets_sha_and_version(tmp_path):
    """A vX.Y.Z tag equal to the declared version publishes both tags."""
    result = _run(tmp_path, "tag", "v0.2.0")
    assert result.returncode == 0
    assert result.stdout.split() == [SHA, "0.2.0"]


def test_mismatched_release_tag_is_rejected(tmp_path):
    """A vX.Y.Z tag that differs from pyproject.toml fails the job."""
    result = _run(tmp_path, "tag", "v9.9.9")
    assert result.returncode != 0
    assert "does not match" in result.stderr


@pytest.mark.parametrize(
    "name", ["release-candidate", "v1.0", "v0.2.0-rc1", "0.2.0", "nightly"]
)
def test_unrelated_tag_gets_only_the_sha(tmp_path, name):
    """Tags that are not exactly vX.Y.Z get no version alias."""
    result = _run(tmp_path, "tag", name)
    assert result.returncode == 0
    assert result.stdout.split() == [SHA]


def test_branch_push_gets_only_the_sha(tmp_path):
    """An ordinary branch push is tagged with the commit sha only."""
    result = _run(tmp_path, "branch", "main")
    assert result.stdout.split() == [SHA]
