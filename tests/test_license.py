"""The license holder and declared license.

The published repository's CI runs no pytest; this runs in the monorepo gate,
which every snapshot is cut after, so a holder or license change reaches a
publish only through a red gate.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_license_names_the_llc_as_holder() -> None:
    lines = (ROOT / "LICENSE").read_text().splitlines()
    assert "Copyright (c) 2026 Ucalegon Three, LLC d/b/a MinPin" in lines


def test_pyproject_declares_mit() -> None:
    lines = (ROOT / "pyproject.toml").read_text().splitlines()
    assert 'license = {text = "MIT"}' in lines
