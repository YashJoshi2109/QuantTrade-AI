import importlib

import pytest


@pytest.fixture(autouse=True)
def _gunicorn_stub(monkeypatch):
    """gunicorn is only installed in the production image; a stub is enough to import the worker class."""
    try:
        import gunicorn  # noqa: F401
        yield          # a generator fixture must yield even when there is nothing to stub
        return
    except ImportError:
        pass
    import sys
    import types

    arbiter = types.ModuleType("gunicorn.arbiter")
    arbiter.Arbiter = type("Arbiter", (), {})
    base = types.ModuleType("gunicorn.workers.base")
    base.Worker = type("Worker", (), {"__init__": lambda self, *a, **k: None})
    workers = types.ModuleType("gunicorn.workers")
    workers.base = base
    g = types.ModuleType("gunicorn")
    g.arbiter, g.workers = arbiter, workers
    for name, mod in (("gunicorn", g), ("gunicorn.arbiter", arbiter), ("gunicorn.workers", workers),
                      ("gunicorn.workers.base", base)):
        monkeypatch.setitem(sys.modules, name, mod)
    sys.modules.pop("uvicorn.workers", None)
    yield
    sys.modules.pop("uvicorn.workers", None)
    sys.modules.pop("app.gunicorn_worker", None)


def _worker(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("UVICORN_LOOP", raising=False)
    else:
        monkeypatch.setenv("UVICORN_LOOP", value)
    sys_mod = importlib.import_module("app.gunicorn_worker")
    return importlib.reload(sys_mod)


def test_default_is_stock_asyncio_with_auto_http(monkeypatch):
    gw = _worker(monkeypatch, None)
    assert gw.QuantUvicornWorker.CONFIG_KWARGS == {"loop": "asyncio", "http": "auto"}


@pytest.mark.parametrize("value,expected", [("uvloop", "uvloop"), ("UVLOOP ", "uvloop"), ("auto", "auto"),
                                            ("asyncio", "asyncio"), ("bogus", "asyncio"), ("", "asyncio")])
def test_loop_comes_from_the_environment_variable(monkeypatch, value, expected):
    gw = _worker(monkeypatch, value)
    assert gw.QuantUvicornWorker.CONFIG_KWARGS["loop"] == expected
    assert gw.QuantUvicornWorker.CONFIG_KWARGS["http"] == "auto"
    _worker(monkeypatch, None)


def test_dockerfile_uses_the_worker_class_and_nothing_installs_uvloop():
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1]
    assert "app.gunicorn_worker.QuantUvicornWorker" in (root / "Dockerfile").read_text()
    offenders = []
    for p in (root / "app").rglob("*.py"):
        t = p.read_text(errors="ignore")
        if "uvloop.install" in t or "set_event_loop_policy" in t:
            offenders.append(str(p))
    assert offenders == []
