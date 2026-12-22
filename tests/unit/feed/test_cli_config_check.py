"""ante feed config check CLI 커맨드 테스트 (#2046).

API 키 네트워크 유효성 3-state(valid/invalid/unknown) 출력을 검증한다.
실 네트워크 호출 없이 source.validate_credentials를 mock한다.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from ante.cli.main import cli
from ante.member.models import Member, MemberRole, MemberType
from tests.unit.feed.datagokr_stub import (
    GATEWAY_NOT_REGISTERED,
    GATEWAY_NULL_KEY,
    V3_PATH,
    DataGoKrStub,
    Reply,
    gateway,
)

_MOCK_MASTER = Member(
    member_id="test-master",
    type=MemberType.HUMAN,
    role=MemberRole.MASTER,
    org="default",
    name="Test Master",
    status="active",
    scopes=[],
)


@pytest.fixture
def runner() -> CliRunner:
    """인증된 상태의 CliRunner — stdout/stderr 분리."""
    r = CliRunner(mix_stderr=False)
    original_invoke = r.invoke

    def _invoke_with_auth(cli_cmd, args=None, **kwargs):  # type: ignore[no-untyped-def]
        with patch("ante.cli.main.authenticate_member") as mock_auth:

            def _set_member(ctx: object) -> None:
                import click

                ctx = click.get_current_context()
                ctx.obj = ctx.obj or {}
                ctx.obj["member"] = _MOCK_MASTER

            mock_auth.side_effect = _set_member
            return original_invoke(cli_cmd, args, **kwargs)

    r.invoke = _invoke_with_auth  # type: ignore[method-assign]
    return r


@pytest.fixture
def data_path(tmp_path: Path) -> str:
    """임시 데이터 디렉토리 경로 (문자열)."""
    return str(tmp_path / "data")


def _set_dart_key(data_path: str) -> None:
    """DART 키만 .env에 설정한다 (DATAGOKR는 미설정)."""
    from ante.feed.config import FeedConfig

    cfg = FeedConfig(data_path)
    cfg.set_api_key("ANTE_DART_API_KEY", "dart-key-value")


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """환경변수 키가 .env를 가리지 않도록 제거한다."""
    monkeypatch.delenv("ANTE_DART_API_KEY", raising=False)
    monkeypatch.delenv("ANTE_DATAGOKR_API_KEY", raising=False)


class TestConfigCheckValid:
    """유효 키 3-state: ✓ 유효."""

    def test_text_shows_valid(
        self, runner: CliRunner, data_path: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _set_dart_key(data_path)
        from ante.feed.sources import dart as dart_mod

        async def _ok(self: object) -> tuple[bool, None]:
            return True, None

        monkeypatch.setattr(dart_mod.DARTSource, "validate_credentials", _ok)
        result = runner.invoke(
            cli, ["feed", "config", "check", "--data-path", data_path]
        )
        assert result.exit_code == 0
        assert "✓ 유효" in result.stdout
        # DATAGOKR는 미설정 → 검증 표시 생략.
        assert "✗ 미설정" in result.stdout

    def test_json_valid_field(
        self, runner: CliRunner, data_path: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _set_dart_key(data_path)
        from ante.feed.sources import dart as dart_mod

        async def _ok(self: object) -> tuple[bool, None]:
            return True, None

        monkeypatch.setattr(dart_mod.DARTSource, "validate_credentials", _ok)
        result = runner.invoke(
            cli,
            ["--format", "json", "feed", "config", "check", "--data-path", data_path],
        )
        assert result.exit_code == 0
        payload = json.loads(result.stdout)
        keys = {k["key"]: k for k in payload["keys"]}
        dart = keys["ANTE_DART_API_KEY"]
        assert dart["set"] is True
        assert dart["valid"] is True
        assert dart["detail"] is None
        # 미설정 키는 검증 생략 → valid=None.
        dg = keys["ANTE_DATAGOKR_API_KEY"]
        assert dg["set"] is False
        assert dg["valid"] is None


class TestConfigCheckInvalid:
    """인증 실패 3-state: ✗ 인증 실패."""

    def test_text_shows_auth_fail(
        self, runner: CliRunner, data_path: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _set_dart_key(data_path)
        from ante.feed.sources import dart as dart_mod

        async def _invalid(self: object) -> tuple[bool, str]:
            return False, "인증 실패 (status=010): 등록되지 않은 키"

        monkeypatch.setattr(dart_mod.DARTSource, "validate_credentials", _invalid)
        result = runner.invoke(
            cli, ["feed", "config", "check", "--data-path", data_path]
        )
        assert result.exit_code == 0
        assert "✗ 인증 실패" in result.stdout

    def test_json_invalid_field(
        self, runner: CliRunner, data_path: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _set_dart_key(data_path)
        from ante.feed.sources import dart as dart_mod

        async def _invalid(self: object) -> tuple[bool, str]:
            return False, "인증 실패 (status=010): 등록되지 않은 키"

        monkeypatch.setattr(dart_mod.DARTSource, "validate_credentials", _invalid)
        result = runner.invoke(
            cli,
            ["--format", "json", "feed", "config", "check", "--data-path", data_path],
        )
        assert result.exit_code == 0
        payload = json.loads(result.stdout)
        keys = {k["key"]: k for k in payload["keys"]}
        dart = keys["ANTE_DART_API_KEY"]
        assert dart["valid"] is False
        assert "010" in dart["detail"]


class TestConfigCheckUnknown:
    """검증 불가(네트워크) 3-state: ? 검증 불가."""

    def test_text_shows_unknown(
        self, runner: CliRunner, data_path: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _set_dart_key(data_path)
        from ante.feed.sources import dart as dart_mod

        async def _unknown(self: object) -> tuple[None, str]:
            return None, "검증 불가 (네트워크): offline"

        monkeypatch.setattr(dart_mod.DARTSource, "validate_credentials", _unknown)
        result = runner.invoke(
            cli, ["feed", "config", "check", "--data-path", data_path]
        )
        assert result.exit_code == 0
        assert "? 검증 불가 (네트워크)" in result.stdout

    def test_json_unknown_field(
        self, runner: CliRunner, data_path: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _set_dart_key(data_path)
        from ante.feed.sources import dart as dart_mod

        async def _unknown(self: object) -> tuple[None, str]:
            return None, "검증 불가 (네트워크): offline"

        monkeypatch.setattr(dart_mod.DARTSource, "validate_credentials", _unknown)
        result = runner.invoke(
            cli,
            ["--format", "json", "feed", "config", "check", "--data-path", data_path],
        )
        assert result.exit_code == 0
        payload = json.loads(result.stdout)
        keys = {k["key"]: k for k in payload["keys"]}
        dart = keys["ANTE_DART_API_KEY"]
        assert dart["valid"] is None
        assert dart["detail"] is not None
        assert "네트워크" in dart["detail"]


class TestConfigCheckOfflineGraceful:
    """offline: source.validate_credentials가 unknown으로 흡수 → 예외 미전파."""

    def test_offline_no_exception_propagation(
        self, runner: CliRunner, data_path: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """validate_credentials가 unknown 반환 시 명령은 exit 0으로 graceful."""
        _set_dart_key(data_path)
        from ante.feed.sources import dart as dart_mod

        async def _offline(self: object) -> tuple[None, str]:
            return None, "검증 불가 (네트워크): Cannot connect to host"

        monkeypatch.setattr(dart_mod.DARTSource, "validate_credentials", _offline)
        result = runner.invoke(
            cli, ["feed", "config", "check", "--data-path", data_path]
        )
        assert result.exit_code == 0
        assert result.exception is None


_FMT_KEYS = ("key", "set", "source", "valid", "detail")


class TestConfigCheckResponseFormat:
    """#2906: JSON이 아닌 응답은 실행 오류가 아니라 검증 불가 (응답 형식)이다."""

    @staticmethod
    def _set_both_keys(data_path: str, monkeypatch: pytest.MonkeyPatch) -> None:
        from ante.feed.config import FeedConfig
        from ante.feed.sources import dart as dart_mod
        from ante.feed.sources import data_go_kr as dg_mod

        cfg = FeedConfig(data_path)
        cfg.set_api_key("ANTE_DART_API_KEY", "TESTKEYFAKE")
        cfg.set_api_key("ANTE_DATAGOKR_API_KEY", "TESTKEYFAKE2")

        async def _non_json(self: object, *args: object) -> object:
            raise json.JSONDecodeError("Expecting value", "<html>TESTKEYFAKE</html>", 0)

        async def _dg_ok(self: object, *args: object) -> object:
            return {"response": {"header": {"resultCode": "00", "resultMsg": "OK"}}}

        monkeypatch.setattr(dart_mod.DARTSource, "_do_request", _non_json)
        monkeypatch.setattr(dg_mod.DataGoKrSource, "_do_request", _dg_ok)

    def test_text_shows_format_unknown(
        self, runner: CliRunner, data_path: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._set_both_keys(data_path, monkeypatch)
        result = runner.invoke(
            cli, ["feed", "config", "check", "--data-path", data_path]
        )
        assert result.exit_code == 0, result.output
        assert result.exception is None
        lines = {
            line.split()[0]: line
            for line in result.stdout.splitlines()
            if line.strip().startswith("ANTE_")
        }
        assert lines["ANTE_DART_API_KEY"].endswith("? 검증 불가 (응답 형식)")
        assert lines["ANTE_DATAGOKR_API_KEY"].endswith("✓ 유효")
        assert "(네트워크)" not in result.stdout
        assert "TESTKEYFAKE" not in result.stdout + result.stderr

    def test_json_shows_format_unknown(
        self, runner: CliRunner, data_path: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._set_both_keys(data_path, monkeypatch)
        result = runner.invoke(
            cli,
            ["--format", "json", "feed", "config", "check", "--data-path", data_path],
        )
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        keys = {k["key"]: k for k in payload["keys"]}
        dart = keys["ANTE_DART_API_KEY"]
        assert sorted(dart) == sorted(_FMT_KEYS)
        assert dart["set"] is True
        assert dart["valid"] is None
        assert dart["detail"] == "검증 불가 (응답 형식): JSON이 아닌 응답"
        dg = keys["ANTE_DATAGOKR_API_KEY"]
        assert sorted(dg) == sorted(_FMT_KEYS)
        assert dg["valid"] is True
        assert dg["detail"] is None
        assert "TESTKEYFAKE" not in result.stdout + result.stderr


# ── data.go.kr V3: 게이트웨이 오류 본문과 설정 검사 (#3710) ───────────────────

_DG_LINE = "ANTE_DATAGOKR_API_KEY"
_PERMISSION = gateway("20", "PERMISSION_DENIED", "권한 없음")


class TestConfigCheckDataGoKrGateway:
    """#3710: 인증·권한 거부는 ✗ 인증 실패, 본문 없는 403은 검증 불가 (네트워크)."""

    @staticmethod
    def _arrange(
        data_path: str, monkeypatch: pytest.MonkeyPatch, stub: DataGoKrStub
    ) -> None:
        from ante.feed.config import FeedConfig
        from ante.feed.sources import dart as dart_mod
        from ante.feed.sources import data_go_kr as dg_mod

        cfg = FeedConfig(data_path)
        cfg.set_api_key("ANTE_DART_API_KEY", "TESTKEYFAKE")
        cfg.set_api_key("ANTE_DATAGOKR_API_KEY", "TEST+KEY/FAKE==")

        async def _dart_ok(self: object) -> tuple[bool, None]:
            return True, None

        monkeypatch.setattr(dart_mod.DARTSource, "validate_credentials", _dart_ok)
        monkeypatch.setitem(
            dg_mod.DataGoKrSource.__init__.__kwdefaults__, "base_url", stub.base_url
        )

    @staticmethod
    def _lines(stdout: str) -> dict[str, str]:
        return {
            line.split()[0]: line
            for line in stdout.splitlines()
            if line.strip().startswith("ANTE_")
        }

    @pytest.mark.parametrize(
        ("reply", "word"),
        [
            (Reply(403, GATEWAY_NOT_REGISTERED), "✗ 인증 실패"),
            (Reply(401, GATEWAY_NULL_KEY), "✗ 인증 실패"),
            (Reply(403, _PERMISSION), "✗ 인증 실패"),
            (Reply(403), "? 검증 불가 (네트워크)"),
        ],
        ids=["403-30", "401-20", "403-permission", "403-nobody"],
    )
    def test_text_word(
        self,
        runner: CliRunner,
        data_path: str,
        monkeypatch: pytest.MonkeyPatch,
        dg_stub: DataGoKrStub,
        reply: Reply,
        word: str,
    ) -> None:
        self._arrange(data_path, monkeypatch, dg_stub)
        dg_stub.script(reply)
        result = runner.invoke(
            cli, ["feed", "config", "check", "--data-path", data_path]
        )
        assert result.exit_code == 0, result.output
        lines = self._lines(result.stdout)
        assert lines[_DG_LINE].endswith(word)
        assert lines["ANTE_DART_API_KEY"].endswith("✓ 유효")
        assert "활용신청" not in result.stdout
        assert "FAKE" not in result.stdout + result.stderr
        assert dg_stub.paths == [V3_PATH]

    @pytest.mark.parametrize(
        ("reply", "valid", "detail"),
        [
            (
                Reply(403, GATEWAY_NOT_REGISTERED),
                False,
                "인증 실패 (code=30, SERVICE_KEY_IS_NOT_REGISTERED_ERROR): "
                "등록되지 않은 서비스키",
            ),
            (
                Reply(401, GATEWAY_NULL_KEY),
                False,
                "인증 실패 (code=20, SERVICE_KEY_IS_NULL): 서비스 접근거부",
            ),
            (
                Reply(403, _PERMISSION),
                False,
                "권한 거부 (code=20, PERMISSION_DENIED): 권한 없음. "
                "활용신청 승인과 접근 권한을 확인한다",
            ),
        ],
        ids=["403-30", "401-20", "403-permission"],
    )
    def test_json_valid_detail(
        self,
        runner: CliRunner,
        data_path: str,
        monkeypatch: pytest.MonkeyPatch,
        dg_stub: DataGoKrStub,
        reply: Reply,
        valid: bool,
        detail: str,
    ) -> None:
        self._arrange(data_path, monkeypatch, dg_stub)
        dg_stub.script(reply)
        result = runner.invoke(
            cli,
            ["--format", "json", "feed", "config", "check", "--data-path", data_path],
        )
        assert result.exit_code == 0, result.output
        keys = {k["key"]: k for k in json.loads(result.stdout)["keys"]}
        dg = keys[_DG_LINE]
        assert sorted(dg) == sorted(_FMT_KEYS)
        assert (dg["valid"], dg["detail"]) == (valid, detail)
        assert (
            keys["ANTE_DART_API_KEY"]["valid"],
            keys["ANTE_DART_API_KEY"]["detail"],
        ) == (
            True,
            None,
        )
        assert "FAKE" not in result.stdout + result.stderr
        assert dg_stub.paths == [V3_PATH]

    def test_json_bodiless_403_is_network(
        self,
        runner: CliRunner,
        data_path: str,
        monkeypatch: pytest.MonkeyPatch,
        dg_stub: DataGoKrStub,
    ) -> None:
        self._arrange(data_path, monkeypatch, dg_stub)
        dg_stub.script(Reply(403))
        result = runner.invoke(
            cli,
            ["--format", "json", "feed", "config", "check", "--data-path", data_path],
        )
        assert result.exit_code == 0, result.output
        dg = {k["key"]: k for k in json.loads(result.stdout)["keys"]}[_DG_LINE]
        assert dg["valid"] is None
        assert dg["detail"].startswith(
            "검증 불가 (네트워크): ClientResponseError: 403, "
        )
        assert "FAKE" not in result.stdout + result.stderr
        assert dg_stub.paths == [V3_PATH]
