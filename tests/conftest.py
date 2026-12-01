from __future__ import annotations

import pathlib

import pytest

import site_fixture


@pytest.fixture(scope="session")
def invented_package(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
    package = tmp_path_factory.mktemp("invented-package") / "package"
    site_fixture.write_package(package)
    return package
