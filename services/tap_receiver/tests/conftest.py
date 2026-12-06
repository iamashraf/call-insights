import sys
from pathlib import Path

import pytest
from insights.storage import LocalStorage

sys.path.insert(0, str(Path(__file__).parent))


@pytest.fixture
def storage(tmp_path: Path) -> LocalStorage:
    return LocalStorage(tmp_path)
