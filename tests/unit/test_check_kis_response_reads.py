"""KIS 어댑터의 dict 읽기 검사기 테스트 (#3548)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_checker() -> ModuleType:
    script_path = REPO_ROOT / "scripts" / "check_kis_response_reads.py"
    spec = importlib.util.spec_from_file_location(
        "check_kis_response_reads", script_path
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load checker: {script_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


checker = _load_checker()

_KIS = """
class A:
    def f(self, body, key):
        a = body.get("rt_cd")
        b = body["msg_cd"]
        c = body.get(key)
        d = body[self.field]

        def inner():
            return body.get("x", "")

        return a, b, c, d, inner

    async def g(self, url):
        async with self._session.get(url) as r:
            return r

def h(session, config: dict[str, int], row) -> list[str]:
    session.get("u")
    config.get("k", default=1)
    rows: list[str] = []
    row[0]
    row["out"] = 1
    return rows
"""
_RESPONSE = """
class KISResponse:
    @classmethod
    def from_payload(cls, raw):
        return raw.get("rt_cd", ""), raw.get("msg_cd", ""), raw.get("msg1")
"""


def _tree(tmp_path: Path, kis: str = _KIS, response: str = _RESPONSE) -> Path:
    broker = tmp_path / "src" / "ante" / "broker"
    broker.mkdir(parents=True)
    (broker / "kis.py").write_text(kis, encoding="utf-8")
    (broker / "kis_overseas.py").write_text("", encoding="utf-8")
    (broker / "kis_response.py").write_text(response, encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    return tmp_path


def _write_baseline(root: Path) -> None:
    assert checker.run(root, True)[0] == checker.EXIT_OK


class TestCounting:
    def test_keys_methods_nested_and_module_functions(self, tmp_path: Path) -> None:
        root = _tree(tmp_path)
        assert checker.measure(root) == {
            "kis.py:A.f": 5,
            "kis_response.py:KISResponse.from_payload": 3,
        }

    def test_formatted_keys_are_reads(self) -> None:
        """서식 문자열의 열쇠도 읽기다. 쓰기와 세션의 요청은 아니다."""
        source = (
            "def f(self, body, n):\n"
            '    a = body[f"output{n}"], body.get(f"last{n}"), body[f"plain"]\n'
            '    body[f"output{n}"] = 1\n'
            '    self._session.get(f"https://{n}")\n'
            "    return a\n"
        )
        assert checker.count_reads(source, "x.py") == {"x.py:f": 3}

    def test_same_source_measures_the_same_twice(self, tmp_path: Path) -> None:
        root = _tree(tmp_path)
        assert checker.measure(root) == checker.measure(root)
        _write_baseline(root)
        first = (root / checker.BASELINE).read_text(encoding="utf-8")
        _write_baseline(root)
        assert (root / checker.BASELINE).read_text(encoding="utf-8") == first

    def test_baseline_is_sorted_one_key_per_line(self, tmp_path: Path) -> None:
        root = _tree(tmp_path)
        _write_baseline(root)
        lines = (root / checker.BASELINE).read_text(encoding="utf-8").splitlines()
        body = lines[1:-1]
        assert lines[0] == "{" and lines[-1] == "}"
        assert body == sorted(body)
        assert all(line.count(":") == 2 for line in body)


class TestCompare:
    def test_added_read_fails(self, tmp_path: Path) -> None:
        root = _tree(tmp_path)
        _write_baseline(root)
        kis = root / "src" / "ante" / "broker" / "kis.py"
        kis.write_text(_KIS + "\ndef z(b):\n    return b['k']\n", encoding="utf-8")
        code, message = checker.run(root, False)
        assert code == checker.EXIT_DIFF
        assert "kis.py:z: 0 -> 1 (응답 읽기가 늘었다)" in message

    def test_removed_read_asks_to_lower_the_baseline(self, tmp_path: Path) -> None:
        root = _tree(tmp_path)
        _write_baseline(root)
        kis = root / "src" / "ante" / "broker" / "kis.py"
        kis.write_text(_KIS.replace('body["msg_cd"]', "None"), encoding="utf-8")
        code, message = checker.run(root, False)
        assert code == checker.EXIT_DIFF
        assert "kis.py:A.f: 5 -> 4 (기준선을 내려라: --write)" in message

    def test_equal_counts_pass(self, tmp_path: Path) -> None:
        root = _tree(tmp_path)
        _write_baseline(root)
        assert checker.run(root, False)[0] == checker.EXIT_OK

    def test_missing_target_is_an_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = _tree(tmp_path)
        _write_baseline(root)
        (root / "src" / "ante" / "broker" / "kis_response.py").unlink()
        assert checker.main(["--root", str(root)]) == checker.EXIT_ERROR
        assert "target missing" in capsys.readouterr().err

    def test_malformed_baseline_is_an_error(self, tmp_path: Path) -> None:
        root = _tree(tmp_path)
        (root / checker.BASELINE).write_text('{"kis.py:f": 0}\n', encoding="utf-8")
        assert checker.main(["--root", str(root)]) == checker.EXIT_ERROR


class TestRepository:
    def test_repository_baseline_matches_the_source(self) -> None:
        code, message = checker.run(REPO_ROOT, False)
        assert code == checker.EXIT_OK, message

    def test_the_response_model_has_one_entry_point(self) -> None:
        keys = [
            k for k in checker.measure(REPO_ROOT) if k.startswith("kis_response.py:")
        ]
        assert keys == [
            "kis_response.py:KISBalanceSummary.from_body",
            "kis_response.py:KISBuyable.from_body",
            "kis_response.py:KISClosedHolding.from_row",
            "kis_response.py:KISFillRow.from_row",
            "kis_response.py:KISHolding.from_row",
            "kis_response.py:KISLivingRow.from_row",
            "kis_response.py:KISOrderOutput.from_body",
            "kis_response.py:KISOrderRow.from_row",
            "kis_response.py:KISOverseasBar.from_row",
            "kis_response.py:KISOverseasBars.from_body",
            "kis_response.py:KISOverseasBuyable.from_body",
            "kis_response.py:KISOverseasHolding.from_row",
            "kis_response.py:KISOverseasOrderRow.from_row",
            "kis_response.py:KISOverseasPlace.from_row",
            "kis_response.py:KISOverseasPrice.from_body",
            "kis_response.py:KISPage.from_body",
            "kis_response.py:KISPrice.from_body",
            "kis_response.py:KISResponse.from_payload",
            "kis_response.py:KISTokenResponse.from_payload",
        ]

    def test_the_overseas_adapter_reads_only_its_rates(self) -> None:
        keys = {
            k: n
            for k, n in checker.measure(REPO_ROOT).items()
            if k.startswith("kis_overseas.py:")
        }
        assert keys == {"kis_overseas.py:KISOverseasAdapter.__init__": 3}

    def test_handle_response_reads_no_dict(self) -> None:
        assert "kis.py:KISBaseAdapter._handle_response" not in checker.measure(
            REPO_ROOT
        )

    def test_the_moved_functions_read_no_dict(self) -> None:
        measured = checker.measure(REPO_ROOT)
        for key in (
            "kis.py:KISDomesticAdapter.place_order",
            "kis.py:KISBaseAdapter._request_paginated",
            "kis.py:KISBaseAdapter._issue_token",
            "kis.py:KISBaseAdapter._raise_token_error",
            "kis.py:KISDomesticAdapter.get_account_balance",
            "kis.py:KISDomesticAdapter.get_positions",
            "kis.py:KISDomesticAdapter.get_account_positions",
            "kis.py:KISDomesticAdapter._holdings",
            "kis.py:KISDomesticAdapter.get_buyable",
            "kis.py:KISDomesticAdapter.get_current_price",
            "kis.py:KISDomesticAdapter.get_order_status",
            "kis.py:KISDomesticAdapter.get_pending_orders",
            "kis.py:KISDomesticAdapter._fill_record",
        ):
            assert key not in measured

    def test_the_fold_reads_only_its_own_dict(self) -> None:
        measured = checker.measure(REPO_ROOT)
        assert measured["kis.py:KISDomesticAdapter._fold_order_history"] == 1
