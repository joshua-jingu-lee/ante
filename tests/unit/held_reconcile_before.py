"""통보가 보류된 종목의 대사를 고치기 전의 소스에서 뜬 표 (#3958).

``NOT_HELD`` 는 보류가 없던 때(``b36915e0``), ``HELD_MAIN`` 은 보류가 들어온 main
(``26889aa1``), ``HELD_UNGUARDED`` 는 받은 행의 대사를 더하고 보류를 보지 않던 때
(``3c658ab9``)의 소스에서 ``_held_reconcile_table`` 을 돌려 낸 글자다. 앞의 둘은 보유가
끊긴 회를 통째로 쉰다. 초록을 만들려고 고치지 않는다.
"""

from __future__ import annotations

type Rows = dict[tuple[str, str, str, str], str]

NOT_HELD: Rows = {
    ("buy", "open", "whole", "whole"): "14:14:14 16:16:16 12:12:12",
    ("buy", "open", "whole", "no_keys"): "14:14:14 14:14:14 14:14:14",
    ("buy", "open", "cut", "whole"): "14:14:14 16:16:16 12:12:12",
    ("buy", "open", "cut", "no_keys"): "14:14:14 14:14:14 14:14:14",
    ("buy", "past", "whole", "whole"): "14:14:14 16:16:16 12:12:12",
    ("buy", "past", "whole", "no_keys"): "14:14:14 14:14:14 14:14:14",
    ("buy", "past", "cut", "whole"): "14:14:14 16:16:16 12:12:12",
    ("buy", "past", "cut", "no_keys"): "14:14:14 14:14:14 14:14:14",
    ("buy", "cancelled", "whole", "whole"): "14:14:14 16:16:16 12:12:12",
    ("buy", "cancelled", "whole", "no_keys"): "14:14:14 14:14:14 14:14:14",
    ("buy", "cancelled", "cut", "whole"): "14:14:14 16:16:16 12:12:12",
    ("buy", "cancelled", "cut", "no_keys"): "14:14:14 14:14:14 14:14:14",
    ("sell", "open", "whole", "whole"): "6:6:6 8:8:8 4:4:4",
    ("sell", "open", "whole", "no_keys"): "6:6:6 6:6:6 6:6:6",
    ("sell", "open", "cut", "whole"): "6:6:6 8:8:8 4:4:4",
    ("sell", "open", "cut", "no_keys"): "6:6:6 6:6:6 6:6:6",
    ("sell", "past", "whole", "whole"): "6:6:6 8:8:8 4:4:4",
    ("sell", "past", "whole", "no_keys"): "6:6:6 6:6:6 6:6:6",
    ("sell", "past", "cut", "whole"): "6:6:6 8:8:8 4:4:4",
    ("sell", "past", "cut", "no_keys"): "6:6:6 6:6:6 6:6:6",
    ("sell", "cancelled", "whole", "whole"): "6:6:6 8:8:8 4:4:4",
    ("sell", "cancelled", "whole", "no_keys"): "6:6:6 6:6:6 6:6:6",
    ("sell", "cancelled", "cut", "whole"): "6:6:6 8:8:8 4:4:4",
    ("sell", "cancelled", "cut", "no_keys"): "6:6:6 6:6:6 6:6:6",
}

HELD_MAIN: Rows = {
    ("buy", "open", "whole", "whole"): "10:14:14 16:20:16 10:14:12",
    ("buy", "open", "whole", "no_keys"): "10:14:14 10:14:14 10:14:14",
    ("buy", "open", "cut", "whole"): "10:14:14 16:20:16 10:14:12",
    ("buy", "open", "cut", "no_keys"): "10:14:14 10:14:14 10:14:14",
    ("buy", "past", "whole", "whole"): "10:14:14 16:20:16 10:14:12",
    ("buy", "past", "whole", "no_keys"): "10:14:14 10:14:14 10:14:14",
    ("buy", "past", "cut", "whole"): "10:14:14 16:20:16 10:14:12",
    ("buy", "past", "cut", "no_keys"): "10:14:14 10:14:14 10:14:14",
    ("buy", "cancelled", "whole", "whole"): "14:18:14 16:20:16 12:16:12",
    ("buy", "cancelled", "whole", "no_keys"): "10:14:14 10:14:14 10:14:14",
    ("buy", "cancelled", "cut", "whole"): "14:18:14 16:20:16 12:16:12",
    ("buy", "cancelled", "cut", "no_keys"): "10:14:14 10:14:14 10:14:14",
    ("sell", "open", "whole", "whole"): "10:6:6 10:6:8 4:0:0",
    ("sell", "open", "whole", "no_keys"): "10:6:6 10:6:6 10:6:6",
    ("sell", "open", "cut", "whole"): "10:6:6 10:6:8 4:0:0",
    ("sell", "open", "cut", "no_keys"): "10:6:6 10:6:6 10:6:6",
    ("sell", "past", "whole", "whole"): "10:6:6 10:6:8 4:0:0",
    ("sell", "past", "whole", "no_keys"): "10:6:6 10:6:6 10:6:6",
    ("sell", "past", "cut", "whole"): "10:6:6 10:6:8 4:0:0",
    ("sell", "past", "cut", "no_keys"): "10:6:6 10:6:6 10:6:6",
    ("sell", "cancelled", "whole", "whole"): "6:2:6 8:4:8 4:0:0",
    ("sell", "cancelled", "whole", "no_keys"): "10:6:6 10:6:6 10:6:6",
    ("sell", "cancelled", "cut", "whole"): "6:2:6 8:4:8 4:0:0",
    ("sell", "cancelled", "cut", "no_keys"): "10:6:6 10:6:6 10:6:6",
}

HELD_UNGUARDED: Rows = {
    ("buy", "open", "whole", "whole"): "10:14:14 16:20:16 10:14:12",
    ("buy", "open", "whole", "no_keys"): "10:14:14 16:20:16 10:14:12",
    ("buy", "open", "cut", "whole"): "10:14:14 16:20:16 10:14:12",
    ("buy", "open", "cut", "no_keys"): "10:14:14 16:20:16 10:14:12",
    ("buy", "past", "whole", "whole"): "10:14:14 16:20:16 10:14:12",
    ("buy", "past", "whole", "no_keys"): "10:14:14 16:20:16 10:14:12",
    ("buy", "past", "cut", "whole"): "14:18:14 16:20:16 12:16:12",
    ("buy", "past", "cut", "no_keys"): "14:18:14 16:20:16 12:16:12",
    ("buy", "cancelled", "whole", "whole"): "14:18:14 16:20:16 12:16:12",
    ("buy", "cancelled", "whole", "no_keys"): "14:18:14 16:20:16 12:16:12",
    ("buy", "cancelled", "cut", "whole"): "14:18:14 16:20:16 12:16:12",
    ("buy", "cancelled", "cut", "no_keys"): "14:18:14 16:20:16 12:16:12",
    ("sell", "open", "whole", "whole"): "10:6:6 10:6:8 4:0:0",
    ("sell", "open", "whole", "no_keys"): "10:6:6 10:6:8 4:0:0",
    ("sell", "open", "cut", "whole"): "10:6:6 10:6:8 4:0:0",
    ("sell", "open", "cut", "no_keys"): "10:6:6 10:6:8 10:6:4",
    ("sell", "past", "whole", "whole"): "10:6:6 10:6:8 4:0:0",
    ("sell", "past", "whole", "no_keys"): "10:6:6 10:6:8 4:0:0",
    ("sell", "past", "cut", "whole"): "10:6:6 10:6:8 4:0:0",
    ("sell", "past", "cut", "no_keys"): "10:6:6 10:6:8 10:6:4",
    ("sell", "cancelled", "whole", "whole"): "6:2:6 8:4:8 4:0:0",
    ("sell", "cancelled", "whole", "no_keys"): "6:2:6 8:4:8 4:0:0",
    ("sell", "cancelled", "cut", "whole"): "6:2:6 8:4:8 4:0:0",
    ("sell", "cancelled", "cut", "no_keys"): "10:6:6 10:6:8 10:6:4",
}
