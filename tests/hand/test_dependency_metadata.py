"""Source installation dependency and namespace boundary regression tests."""

from pathlib import Path
from typing import Any

import tomli
from packaging.requirements import Requirement


def _project_metadata() -> dict[str, Any]:
    return tomli.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]


def test_runtime_dependency_surface_is_transport_only() -> None:
    project = _project_metadata()
    requirements = tuple(Requirement(value) for value in project["dependencies"])

    assert tuple(requirement.name for requirement in requirements) == (
        "linkerbot-transport",
    )
    assert all(requirement.name != "numpy" for requirement in requirements)


def test_transport_dependencies_request_backends_on_compatible_versions() -> None:
    project = _project_metadata()
    for value, extras in (
        (project["dependencies"][0], {"all"}),
        (project["optional-dependencies"]["rs485"][0], {"rs485"}),
    ):
        requirement = Requirement(value)
        assert requirement.name == "linkerbot-transport"
        assert requirement.extras == extras
        assert requirement.marker is None
        assert "1.0.2" not in requirement.specifier
        assert "2.0.0a1" not in requirement.specifier
        assert "2.0.0a2" not in requirement.specifier
        assert "2.0.0a3" not in requirement.specifier
        assert "2.0.0a4" not in requirement.specifier
        assert "2.0.0a5" not in requirement.specifier
        assert "2.0.0rc1" not in requirement.specifier
        assert "2.0.0" not in requirement.specifier
        assert "2.1.0" not in requirement.specifier
        assert "2.1.1" in requirement.specifier
        assert "3.0.0" not in requirement.specifier


def test_distribution_discovers_only_the_linkerbot_hand_namespace() -> None:
    metadata = tomli.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    package_find = metadata["tool"]["setuptools"]["packages"]["find"]

    assert package_find["include"] == ["linkerbot_hand*"]
    assert package_find["namespaces"] is False


def test_removed_implementation_namespaces_have_no_python_sources() -> None:
    removed_roots = (
        Path("src/linkerbot/hand"),
        Path("src/linkerbot_hand/backends"),
        Path("src/linkerbot_hand/commands"),
        Path("src/linkerbot_hand/contracts"),
    )

    remaining = tuple(
        source
        for root in removed_roots
        for source in root.rglob("*.py")
        if source.is_file()
    )

    assert remaining == ()
