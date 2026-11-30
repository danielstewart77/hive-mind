"""The bots name the surfaces code they really run (story 935).

A container that was not rebuilt keeps running the code it was built with, and
nothing said so. `surfaces.version` asks the installed package, and a container
whose package is missing or is not the named version is reported, not assumed.
"""

import json
from importlib import metadata

import pytest

from surfaces import version


def test_the_installed_package_version_is_what_the_check_reports(capsys):
    expected = metadata.version("hive-surfaces")

    code = version.main(["--expect", expected])

    report = json.loads(capsys.readouterr().out)
    assert code == 0 and report["installed"] == expected and "problem" not in report


def test_a_container_on_another_version_than_the_release_names_is_reported_not_passed(capsys):
    code = version.main(["--expect", "0.0.1-not-this"])

    report = json.loads(capsys.readouterr().out)
    assert code == 1 and "was not rebuilt" in report["problem"]


def test_a_container_without_the_package_is_reported_as_not_on_the_in_repo_surfaces(
        monkeypatch, capsys):
    def missing(name):
        raise metadata.PackageNotFoundError(name)
    monkeypatch.setattr(version.metadata, "version", missing)

    code = version.main([])

    report = json.loads(capsys.readouterr().out)
    assert code == 1 and report["installed"] is None and "not installed" in report["problem"]


@pytest.mark.parametrize("entry", ["telegram", "discord"])
def test_each_bot_logs_the_surfaces_version_when_it_starts(entry, monkeypatch, caplog):
    import asyncio
    import importlib
    import logging

    module = importlib.import_module(f"surfaces.{entry}")

    async def nothing(*args, **kwargs):
        return None
    monkeypatch.setattr(module, f"run_{entry}_bot", nothing)
    monkeypatch.setattr(module.claims, "install_claim_resolver", lambda surface: None)
    monkeypatch.setattr(module.claims, "adopt_claim", nothing)
    monkeypatch.setattr(module, "configure", lambda cfg: None)
    monkeypatch.setattr(module, "surface_config", lambda surface: None)
    caplog.set_level(logging.INFO, logger="hive-mind-surfaces")

    asyncio.run(module._run())

    assert f"surface {entry} starting on hive-surfaces {version.installed_version()}" in caplog.text
