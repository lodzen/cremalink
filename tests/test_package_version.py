"""Top-level package version resolution."""

from importlib.metadata import PackageNotFoundError

import cremalink


def test_package_version_uses_the_distribution_name(monkeypatch):
    seen = []

    def fake_version(distribution: str) -> str:
        seen.append(distribution)
        return "2.0.0.dev16"

    monkeypatch.setattr(cremalink, "version", fake_version)

    assert cremalink._package_version() == "2.0.0.dev16"
    assert seen == ["cremalink-lodzen"]


def test_package_version_falls_back_when_not_installed(monkeypatch):
    def missing_distribution(distribution: str) -> str:
        raise PackageNotFoundError(distribution)

    monkeypatch.setattr(cremalink, "version", missing_distribution)

    assert cremalink._package_version() == "0.0.0"
