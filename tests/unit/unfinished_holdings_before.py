"""보유가 끝까지 오지 않는 동안의 규칙의 판정 — 고치기 전의 소스에서 뜬 표 (#3933).

``_holdings_verdicts`` 를 고치기 전의 소스(``3957fdf3``)에서 돌린 출력이다. 칸의 차례는
그 모듈의 ``CELLS`` 이고 글자는 때마다의 매수다(``o`` 는 나감, ``x`` 는 거부). 제품을
고칠 때 따라 고치지 않는다.
"""

from __future__ import annotations

BEFORE: dict[tuple[str, str], str] = {
    ("unrealized", "whole"): (
        "oxxxx ooooo ooooo oxxxx ooooo ooooo oxxxx ooooo ooooo oxxxx ooooo ooooo "
        "oxxxx ooooo ooooo oxxxx ooooo ooooo oxxxx ooooo ooooo oxxxx ooooo ooooo "
        "oxxxx ooooo ooooo oxxxx ooooo ooooo oxxxx ooooo ooooo oxxxx ooooo ooooo "
        "xxxxx xoooo xoooo xxxxx xoooo xoooo xxxxx xoooo xoooo xxxxx xoooo xoooo "
        "xxxxx xoooo xoooo xxxxx xoooo xoooo xxxxx xoooo xoooo xxxxx xoooo xoooo "
        "xxxxx xoooo xoooo xxxxx xoooo xoooo xxxxx xoooo xoooo xxxxx xoooo xoooo"
    ),
    ("unrealized", "no_keys"): (
        "oxxxx ooooo ooooo oxxxx ooooo ooooo oxxxx ooooo ooooo oxxxx oxxxx oxxxx "
        "oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx ooooo ooooo oxxxx ooooo ooooo "
        "oxxxx ooooo ooooo oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx "
        "xxxxx xoooo xoooo xxxxx xoooo xoooo xxxxx xoooo xoooo xxxxx xxxxx xxxxx "
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xoooo xoooo xxxxx xoooo xoooo "
        "xxxxx xoooo xoooo xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx"
    ),
    ("unrealized", "last_page"): (
        "oxxxx ooooo ooooo oxxxx ooooo ooooo oxxxx ooooo ooooo oxxxx oxxxx oxxxx "
        "oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx ooooo ooooo oxxxx ooooo ooooo "
        "oxxxx ooooo ooooo oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx "
        "xxxxx xoooo xoooo xxxxx xoooo xoooo xxxxx xoooo xoooo xxxxx xxxxx xxxxx "
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xoooo xoooo xxxxx xoooo xoooo "
        "xxxxx xoooo xoooo xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx"
    ),
    ("unrealized", "key_not_text"): (
        "oooxx oooxx oooxx oooxx oooxx oooxx oooxx oooxx oooxx oooxx oooxx oooxx "
        "oooxx oooxx oooxx oooxx oooxx oooxx oooxx oooxx oooxx oooxx oooxx oooxx "
        "oooxx oooxx oooxx oooxx oooxx oooxx oooxx oooxx oooxx oooxx oooxx oooxx "
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx "
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx "
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx"
    ),
    ("exposure", "whole"): (
        "ooooo ooooo oxxxx ooooo ooooo oxxxx ooooo ooooo oxxxx ooooo ooooo oxxxx "
        "ooooo ooooo oxxxx ooooo ooooo oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx "
        "oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx "
        "ooooo ooooo oxxxx ooooo ooooo oxxxx ooooo ooooo oxxxx ooooo ooooo oxxxx "
        "ooooo ooooo oxxxx ooooo ooooo oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx "
        "oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx"
    ),
    ("exposure", "no_keys"): (
        "ooooo ooooo oxxxx ooooo ooooo oxxxx ooooo ooooo oxxxx oxxxx oxxxx oxxxx "
        "ooooo ooooo oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx "
        "oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx "
        "ooooo ooooo oxxxx ooooo ooooo oxxxx ooooo ooooo oxxxx oxxxx oxxxx oxxxx "
        "ooooo ooooo oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx "
        "oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx"
    ),
    ("exposure", "last_page"): (
        "ooooo ooooo oxxxx ooooo ooooo oxxxx ooooo ooooo oxxxx oxxxx oxxxx oxxxx "
        "ooooo ooooo oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx "
        "oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx "
        "ooooo ooooo oxxxx ooooo ooooo oxxxx ooooo ooooo oxxxx oxxxx oxxxx oxxxx "
        "ooooo ooooo oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx "
        "oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx"
    ),
    ("exposure", "key_not_text"): (
        "ooooo ooooo oxxxx ooooo ooooo ooooo oxxxx oxxxx oxxxx ooooo ooooo oxxxx "
        "ooooo ooooo ooooo oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx ooooo ooooo ooooo "
        "oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx ooooo ooooo ooooo oxxxx oxxxx oxxxx "
        "oxxxx oxxxx oxxxx ooooo ooooo oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx "
        "ooooo ooooo oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx "
        "oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx oxxxx"
    ),
    ("size", "whole"): (
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx "
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx "
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx "
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx "
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx "
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx"
    ),
    ("size", "no_keys"): (
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx "
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx "
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx "
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx "
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx "
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx"
    ),
    ("size", "last_page"): (
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx "
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx "
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx "
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx "
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx "
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx"
    ),
    ("size", "key_not_text"): (
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx "
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx "
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx "
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx "
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx "
        "xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx xxxxx"
    ),
    ("size_wide", "whole"): (
        "ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo "
        "ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo "
        "ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo "
        "ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo "
        "ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo "
        "ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo"
    ),
    ("size_wide", "no_keys"): (
        "ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo "
        "ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo "
        "ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo "
        "ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo "
        "ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo "
        "ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo"
    ),
    ("size_wide", "last_page"): (
        "ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo "
        "ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo "
        "ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo "
        "ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo "
        "ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo "
        "ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo"
    ),
    ("size_wide", "key_not_text"): (
        "ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo "
        "ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo "
        "ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo "
        "ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo "
        "ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo "
        "ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo ooooo"
    ),
}
