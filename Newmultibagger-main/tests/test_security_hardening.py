from pathlib import Path
from unittest.mock import Mock

from fastapi import BackgroundTasks

from modules import auth


class _Request:
    scope = {"type": "http"}
    query_params = {}


def test_master_api_key_uses_constant_time_comparison(monkeypatch):
    monkeypatch.setenv("SOVEREIGN_API_KEY", "master-secret")
    compare_digest = Mock(return_value=True)
    monkeypatch.setattr(auth.secrets, "compare_digest", compare_digest)

    result = auth.get_api_key(_Request(), BackgroundTasks(), api_key="master-secret")

    assert result == "master-secret"
    compare_digest.assert_called_once_with("master-secret", "master-secret")


def test_docker_context_excludes_environment_files():
    dockerignore = Path(__file__).parents[1] / ".dockerignore"
    patterns = set(dockerignore.read_text(encoding="utf-8").splitlines())

    assert {".env", ".env.local", ".env.production"} <= patterns


def test_regression_copy_excludes_live_state_and_environment(tmp_path, monkeypatch):
    from scripts import run_regressions

    source = tmp_path / "application"
    destination = tmp_path / "isolated"
    source.mkdir()
    visible = [
        "tests/test_new.py", "modules/source.py", ".dockerignore",
        ".env", ".env.local", "runtime/stocks.db", "runtime/models/model.pkl", "data_cache.db",
    ]
    for name in visible:
        file = source / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(name, encoding="utf-8")
    monkeypatch.setattr(run_regressions, "PROJECT_ROOT", source)
    monkeypatch.setattr(
        run_regressions.subprocess, "check_output",
        lambda *_args, **_kwargs: ("\0".join(visible) + "\0").encode(),
    )
    run_regressions.copy_application(destination)
    for name in visible[:3]:
        assert (destination / name).read_text(encoding="utf-8") == name
    for name in visible[3:]:
        assert not (destination / name).exists()
