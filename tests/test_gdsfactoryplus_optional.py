"""gdsfactoryplus is an opt-in extra (`pip install gf180mcu[gdsfactoryplus]`); a plain install never pulls it."""

import pathlib
import subprocess
import sys
import tomllib

ROOT = pathlib.Path(__file__).parent.parent
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())
DIST = PYPROJECT["project"]["name"]


def _has_gfp(requirements: list[str]) -> bool:
    return any(r.lower().startswith("gdsfactoryplus") for r in requirements)


def test_pyproject_declares_gfp_only_as_opt_in_extra() -> None:
    project = PYPROJECT["project"]
    extras = project["optional-dependencies"]
    assert _has_gfp(extras["gdsfactoryplus"])
    assert not _has_gfp(project["dependencies"])
    for name, reqs in extras.items():
        if name != "gdsfactoryplus":
            assert not _has_gfp(reqs), name
    dev = PYPROJECT["dependency-groups"]["dev"]
    assert f"{DIST}[gdsfactoryplus]" not in dev
    assert not _has_gfp(dev)
    for group, reqs in PYPROJECT["dependency-groups"].items():
        assert not _has_gfp(reqs), group


def test_other_extras_export_without_gfp() -> None:
    out = subprocess.run(
        [
            "uv",
            "export",
            "--frozen",
            "--no-dev",
            "--all-extras",
            "--no-extra",
            "gdsfactoryplus",
            "--no-hashes",
            "--no-emit-project",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    bad = [
        ln
        for ln in out.splitlines()
        if ln.lower().startswith(("gdsfactoryplus", "gsim"))
    ]
    assert not bad, bad


def test_default_closure_exports_without_gfp() -> None:
    out = subprocess.run(
        ["uv", "export", "--frozen", "--no-hashes", "--no-emit-project"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    bad = [
        ln
        for ln in out.splitlines()
        if ln.lower().startswith(("gdsfactoryplus", "gsim"))
    ]
    assert not bad, bad


def test_import_does_not_pull_gfp() -> None:
    code = "import sys, gf180mcu; assert 'gdsfactoryplus' not in sys.modules"
    subprocess.run([sys.executable, "-c", code], check=True)
