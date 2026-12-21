from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from saleae_tools import automation, session


@pytest.fixture
def mock_bench(monkeypatch):
    """A fake Logic 2 bench: one Logic Pro 16 manager and a timed capture, no hardware."""
    manager, capture = Mock(), Mock()
    manager.get_app_info.return_value.app_version = "test-logic"
    manager.get_devices.return_value = [
        SimpleNamespace(device_id="test-device", device_type="LOGIC_PRO_16", is_simulation=False)
    ]
    manager.load_capture.return_value = capture
    connect = Mock(return_value=nullcontext(manager))
    timed = Mock(return_value=capture)
    monkeypatch.setattr(automation, "connect", connect)
    monkeypatch.setattr(automation, "capture_timed", timed)
    monkeypatch.setattr(session, "version", lambda name: "test-client")
    return SimpleNamespace(manager=manager, capture=capture, connect=connect, timed=timed)
