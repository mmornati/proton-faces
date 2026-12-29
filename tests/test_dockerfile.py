from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _runtime_stage(dockerfile: str) -> str:
    return (ROOT / dockerfile).read_text().rsplit("\nFROM ", 1)[-1]


def test_app_image_owns_data_dir_before_dropping_root():
    # A fresh named volume copies the ownership of /data from the image. If
    # the directory is missing the volume is root-owned and the UID 1000
    # process cannot create DATA_DIR/work (demo profile: no bridge container
    # initialises the volume first).
    stage = _runtime_stage("app/Dockerfile")
    chown = re.search(r"^RUN mkdir -p /data && chown 1000:1000 /data$", stage, re.M)
    user = re.search(r"^USER 1000:1000$", stage, re.M)
    assert chown and user
    assert chown.start() < user.start()
