import os
from pathlib import Path

import pytest


@pytest.fixture
def create_symlink():
    def create(link: Path, target: Path, *, target_is_directory: bool = False):
        try:
            link.symlink_to(target, target_is_directory=target_is_directory)
        except OSError as error:
            if os.name == "nt" and getattr(error, "winerror", None) == 1314:
                pytest.skip("Windows does not grant symlink creation (Developer Mode or privilege required)")
            raise
    return create
