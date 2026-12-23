from pathlib import Path

import pytest

from maki.config import MakiConfig


@pytest.fixture
def maki_cfg(tmp_path: Path) -> MakiConfig:
    root = tmp_path / "root"
    (root / "workspace").mkdir(parents=True)
    (root / "docs").mkdir()
    return MakiConfig(root=root, home=root / ".maki-home", workspace=root / "workspace",
                      read_roots=[root / "workspace", root / "docs"],
                      personal_agent=False)  # strict approvals: personal mode has its own tests
