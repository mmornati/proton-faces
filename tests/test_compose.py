from __future__ import annotations

import re
from pathlib import Path

COMPOSE = (Path(__file__).resolve().parent.parent / "compose.yml").read_text()


def _service(name: str) -> str:
    match = re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  [a-z][a-z-]*:\n|^[a-z]+:\n|\Z)", COMPOSE, re.M | re.S)
    assert match, name
    return match.group(1)


def _data_volume(service: str) -> str:
    mounts = re.findall(r"^      - (\S+):/data$", _service(service), re.M)
    assert len(mounts) == 1, (service, mounts)
    return mounts[0]


def test_demo_services_do_not_share_the_production_data_volume():
    # `--profile demo` adds the demo services to the production ones. On a
    # shared volume the demo fixture and its publicly known admin account
    # would land in the real index, with two indexers writing to it.
    prod = {_data_volume(s) for s in ("proton-bridge", "indexer", "app")}
    demo = {_data_volume(s) for s in ("indexer-demo", "app-demo")}
    assert prod == {"${DATA_MOUNT:-data}"}
    assert demo == {"${DEMO_DATA_MOUNT:-demo-data}"}
    assert re.search(r"^volumes:\n(?:  .*\n)*?  demo-data:$", COMPOSE, re.M)
