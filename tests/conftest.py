import os
import sys
from pathlib import Path

import pytest

DEV = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(DEV))


@pytest.fixture(autouse=True)
def _isolated_data(tmp_path, monkeypatch):
    """每个测试独立的数据目录（调用日志、数据库），不污染 dev/data。
    测试一律不读 dev/.env.local（D-017 起里面有真 Key）：OPC_ENV_FILE 指向不存在的临时文件。"""
    monkeypatch.setenv("OPC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OPC_ENV_FILE", str(tmp_path / "no-such.env.local"))
    monkeypatch.setenv("OPC_PROVIDER", "mock")
    yield


@pytest.fixture
def fac():
    from onedept.factory import load_factory
    return load_factory()


@pytest.fixture
def db(tmp_path):
    from onedept.timeline.db import DB
    d = DB(str(tmp_path / "t.db"))
    yield d
    d.close()


@pytest.fixture
def mock_provider():
    from onedept.providers.base import get_provider
    return get_provider("mock", run_id="test")
