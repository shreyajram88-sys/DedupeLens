import pytest


@pytest.fixture(autouse=True)
def data_dir(tmp_path_factory, monkeypatch):
    """Give every test its own data folder, never the user's real one."""
    path = tmp_path_factory.mktemp("dedupelens_data")
    monkeypatch.setenv("DEDUPELENS_HOME", str(path))
    return path
