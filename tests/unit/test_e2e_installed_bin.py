"""설치된 ``ante``로 e2e를 도는 이음매 (#3785). 서버와 신호 없이 돈다."""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Iterator

import pytest

from tests.e2e import harness
from tests.e2e.harness import DaemonHarness


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[DaemonHarness]:
    """임시 루트만 만든 하네스. ``cleanup``은 신호를 다루므로 부르지 않는다."""
    monkeypatch.delenv("ANTE_E2E_INSTALLED_BIN", raising=False)
    monkeypatch.delenv(harness.RECORD_DIR_ENV, raising=False)
    made = DaemonHarness.create()
    try:
        yield made
    finally:
        made._close_log()
        shutil.rmtree(made.root)


class TestWithoutTheVariable:
    """변수가 없으면 명령줄과 환경이 이음매를 넣기 전과 글자까지 같다."""

    def test_argv(self, env: DaemonHarness) -> None:
        assert env.cli_argv("bot", "list") == [
            sys.executable,
            "-m",
            "ante",
            "--format",
            "json",
            "bot",
            "list",
        ]

    def test_env(self, env: DaemonHarness) -> None:
        expected = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": f"{env.root}/home",
            "ANTE_CONFIG_DIR": f"{env.root}/config",
            "ANTE_TOKEN_FILE": f"{env.root}/no-token",
            "PYTHONPATH": f"{harness.ante_src_dir()}{os.pathsep}{harness.NETGUARD_DIR}",
            "PYTHONDONTWRITEBYTECODE": "1",
            "LC_ALL": "C.UTF-8",
            "PYTHONIOENCODING": "utf-8",
            "ANTE_E2E_NETGUARD_LOG": f"{env.root}/net-attempts.jsonl",
            "ANTE_E2E_NETGUARD_MARKER": f"{env.root}/netguard-pids",
        }
        assert env.env() == expected

        env.allow_mock_live = True
        env.cancel_gate = True
        env.token = "t"
        assert env.env() == expected | {
            "ANTE_E2E_ALLOW_MOCK_LIVE": "1",
            "ANTE_E2E_MOCK_LIVE_MARKER": f"{env.root}/mock-live-pids",
            "ANTE_E2E_CANCEL_GATE_DIR": f"{env.root}/cancel-gate",
            "ANTE_E2E_CANCEL_GATE_MARKER": f"{env.root}/cancel-gate-pids",
            "ANTE_MEMBER_TOKEN": "t",
        }
