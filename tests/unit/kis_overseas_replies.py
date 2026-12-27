"""해외 조회의 고정 자료를 읽는 하나뿐인 자리 (#3932).

``tests/fixtures/kis_overseas`` 의 ``spec`` 은 개발자 포털의 명세의 예시이고
``observed`` 는 실제 응답이다. 지금은 ``spec`` 만 있다. 한 파일은 조회 도구의 기록
하나와 같은 꼴(``request`` 의 ``name`` 과 ``params``, ``response`` 의 ``body``)이고,
파일을 넣으면 같은 테스트가 그것도 돌린다.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1] / "fixtures" / "kis_overseas"


def records(name: str) -> dict[str, dict[str, Any]]:
    """그 이름의 조회의 기록들. 열쇠는 폴더와 파일의 이름이다."""
    found = {}
    for folder in ("spec", "observed"):
        for path in sorted((ROOT / folder).glob("*.json")):
            record = json.loads(path.read_text(encoding="utf-8"))
            if record["request"]["name"] == name:
                found[f"{folder}/{path.stem}"] = record
    return found


def price_body(**output: Any) -> dict[str, Any]:
    """명세의 예시의 현재가의 본문에서 ``output`` 의 칸을 바꾼 것."""
    body = copy.deepcopy(records("price")["spec/price"]["response"]["body"])
    body["output"].update(output)
    return dict(body)
