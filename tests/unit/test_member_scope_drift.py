"""Scope vocabulary 와 문서의 표 drift 검증 (#1439, #3623).

``guide/agent.md`` 의 "Scope 전체 목록" 표에서 빈칸이 아닌 칸의 집합
(도메인과 수준)이 ``src/ante/member/scopes.py`` 의 ``SCOPE_VOCABULARY`` 와
정확히 같은지, ``docs/specs/member/02-design-decisions.md`` 의 멤버 유형 표와
권한 수준 표의 값이 코드의 값과 같은지 정적으로 잠근다.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from ante.member.models import MemberRole, MemberType
from ante.member.scopes import SCOPE_VOCABULARY

_REPO_ROOT = Path(__file__).resolve().parents[2]
SPEC_DOC_PATH = _REPO_ROOT / "docs" / "specs" / "member" / "02-design-decisions.md"
GUIDE_DOC_PATH = _REPO_ROOT / "guide" / "agent.md"

_GUIDE_SECTION = "## Scope 전체 목록"
_GUIDE_HEADER = "| 도메인 | read | write | admin | run |"
_LEVELS = ("read", "write", "admin", "run")

_DOMAIN_ROW_RE = re.compile(
    r"^\|\s*`(?P<domain>[a-z_]+)`\s*"
    r"\|\s*(?P<read>[^|]*?)\s*"
    r"\|\s*(?P<write>[^|]*?)\s*"
    r"\|\s*(?P<admin>[^|]*?)\s*"
    r"\|\s*(?P<run>[^|]*?)\s*"
    r"\|\s*$"
)


def _parse_guide_scope_table() -> frozenset[str]:
    """가이드의 scope 표에서 빈칸이 아닌 칸을 ``도메인:수준`` 집합으로 반환한다."""
    lines = GUIDE_DOC_PATH.read_text(encoding="utf-8").splitlines()
    section_idx = next(
        (i for i, line in enumerate(lines) if line.strip() == _GUIDE_SECTION), None
    )
    assert section_idx is not None, (
        f"가이드에서 {_GUIDE_SECTION!r} 절을 찾지 못했습니다: {GUIDE_DOC_PATH}"
    )
    header_idx: int | None = None
    for idx in range(section_idx + 1, len(lines)):
        stripped = lines[idx].strip()
        if stripped.startswith("## "):
            break
        if stripped == _GUIDE_HEADER:
            header_idx = idx
            break
    assert header_idx is not None, (
        f"{_GUIDE_SECTION!r} 절에서 표 헤더 {_GUIDE_HEADER!r} 를 찾지 못했습니다."
    )
    scopes: set[str] = set()
    domains_seen: set[str] = set()
    for line in lines[header_idx + 2 :]:
        if not line.strip().startswith("|"):
            break
        m = _DOMAIN_ROW_RE.match(line.strip())
        if not m:
            pytest.fail(f"가이드 scope 표의 행 파싱 실패: {line!r}")
        domain = m.group("domain")
        assert domain not in domains_seen, f"가이드 scope 표의 도메인 중복: {domain!r}"
        domains_seen.add(domain)
        for level in _LEVELS:
            if m.group(level).strip():
                scopes.add(f"{domain}:{level}")
    assert domains_seen, "가이드 scope 표에 행이 없습니다."
    return frozenset(scopes)


class TestGuideScopeTableDrift:
    def test_guide_scope_table_equals_vocabulary(self) -> None:
        """가이드 scope 표의 빈칸이 아닌 칸 집합이 ``SCOPE_VOCABULARY`` 와 같다."""
        guide_scopes = _parse_guide_scope_table()
        assert sorted(guide_scopes - SCOPE_VOCABULARY) == []
        assert sorted(SCOPE_VOCABULARY - guide_scopes) == []


def _parse_spec_table_columns(header_prefix: str, width: int) -> list[list[str]]:
    """``header_prefix`` 로 시작하는 표의 행마다 앞 ``width`` 칸의 백틱 값을 모은다."""
    lines = SPEC_DOC_PATH.read_text(encoding="utf-8").splitlines()
    header_idx = next(
        (i for i, line in enumerate(lines) if line.startswith(header_prefix)), None
    )
    assert header_idx is not None, (
        f"spec doc 에서 표 헤더 {header_prefix!r} 를 찾지 못했습니다: {SPEC_DOC_PATH}"
    )
    rows: list[list[str]] = []
    for line in lines[header_idx + 2 :]:
        if not line.strip().startswith("|"):
            break
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        values: list[str] = []
        for cell in cells[:width]:
            m = re.fullmatch(r"`([a-z_]+)`", cell)
            if not m:
                pytest.fail(f"표 {header_prefix!r} 의 행 파싱 실패: {line!r}")
            values.append(m.group(1))
        rows.append(values)
    assert rows, f"표 {header_prefix!r} 에 행이 없습니다."
    return rows


class TestMemberTableDrift:
    def test_member_type_role_table_matches_enums(self) -> None:
        """멤버 타입과 역할 표의 값 집합이 ``MemberType``·``MemberRole`` 과 같다."""
        rows = _parse_spec_table_columns("| 타입 | 역할 |", 2)
        assert {row[0] for row in rows} == {t.value for t in MemberType}
        assert {row[1] for row in rows} == {r.value for r in MemberRole}

    def test_scope_level_table_matches_vocabulary_suffixes(self) -> None:
        """권한 수준 표의 수준 열이 ``SCOPE_VOCABULARY`` 의 접미사 집합과 같다."""
        rows = _parse_spec_table_columns("| 수준 |", 1)
        suffixes = {scope.split(":", 1)[1] for scope in SCOPE_VOCABULARY}
        assert {row[0] for row in rows} == suffixes
