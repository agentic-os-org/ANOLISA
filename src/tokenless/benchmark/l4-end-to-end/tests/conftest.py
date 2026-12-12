# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

import sys
from pathlib import Path

import pytest


@pytest.fixture(params=["symlink", "junction"] if sys.platform == "win32" else ["symlink"])
def link_host_archive(request):
    """Exercise directory junctions even on Windows accounts without symlink rights."""

    def create(link: Path, archive: Path) -> None:
        if request.param == "junction":
            import _winapi

            _winapi.CreateJunction(str(archive), str(link))
            return
        try:
            link.symlink_to(archive, target_is_directory=True)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("Windows account cannot create a fixture symlink")
            raise

    return create
