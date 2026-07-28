"""Тестовое окружение: поднимает мок 1С OData на реальном HTTP-порту.

Мок гоняется настоящим сервером (а не подменой транспорта), чтобы тесты ловили
ошибки самого HTTP-клиента: заголовки, кодировки, $format, коды ответов.
"""

from __future__ import annotations

import socket
import sys
import threading
import time
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "mock"))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="session")
def mock_server() -> str:
    import uvicorn

    import mock_odata

    port = _free_port()
    config = uvicorn.Config(mock_odata.app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 20
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError("мок 1С не поднялся")
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture()
def base_url(mock_server: str) -> str:
    requests.post(f"{mock_server}/__reset", timeout=10)
    return f"{mock_server}/onec_bridge/odata/standard.odata"


@pytest.fixture()
def state(mock_server: str):
    def _state(entity_set: str) -> dict:
        return requests.get(f"{mock_server}/__state/{entity_set}", timeout=10).json()

    return _state


@pytest.fixture()
def ruleset():
    from onec_bridge.rules import RuleSet

    return RuleSet.load(ROOT / "config" / "rules.yml")


@pytest.fixture()
def repo(base_url: str):
    from onec_bridge.odata import BridgeRepository, OneCODataClient

    return BridgeRepository(OneCODataClient(base_url, "bridge", "bridge"))
