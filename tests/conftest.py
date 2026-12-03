import pytest

from keysound.tone import BUILTIN_SWITCHES, SWITCHES


@pytest.fixture(autouse=True)
def _isolated_dirs(tmp_path, monkeypatch):
    for var in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR", "XDG_DATA_HOME", "APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(var, str(tmp_path / "env" / var))
    yield
    for k in [k for k in SWITCHES if k not in BUILTIN_SWITCHES]:
        del SWITCHES[k]
