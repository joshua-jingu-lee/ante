"""KIS 응답 본문의 공통 필드(결과 코드·메시지 코드·메시지)를 한 입구에서 읽는 모델."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Collection


def text_or_empty(value: object) -> str:
    """응답의 코드·메시지 필드가 문자열이면 그 값, 아니면 빈 문자열."""
    return value if isinstance(value, str) else ""


@dataclass(frozen=True, slots=True, eq=False)
class KISResponse:
    """해석한 응답 본문(객체)의 공통 필드.

    ``rt_cd``·``msg_cd``는 키가 없으면 ``""``, ``msg1``은 ``None``이다. 값의 타입은
    본문 그대로이고, ``body``는 해석한 원래 객체다.
    """

    rt_cd: Any
    msg_cd: Any
    msg1: Any
    body: dict[str, Any]

    @classmethod
    def from_payload(cls, raw: object) -> KISResponse | None:
        """해석한 본문이 객체면 모델, 아니면 ``None``."""
        if not isinstance(raw, dict):
            return None
        return cls(
            rt_cd=raw.get("rt_cd", ""),
            msg_cd=raw.get("msg_cd", ""),
            msg1=raw.get("msg1"),
            body=raw,
        )

    @property
    def is_http_rejection(self) -> bool:
        """비200 응답의 거부 여부(키 없음·``""``·``"0"``은 아님, ``null``은 거부)."""
        return self.rt_cd not in ("", "0")

    @property
    def msg_cd_is_text(self) -> bool:
        """메시지 코드가 문자열인지."""
        return isinstance(self.msg_cd, str)

    @property
    def code(self) -> str:
        """문자열인 메시지 코드, 아니면 빈 문자열."""
        return text_or_empty(self.msg_cd)

    @property
    def message(self) -> str:
        """문자열인 메시지의 앞뒤 공백을 걷은 값, 아니면 빈 문자열."""
        return text_or_empty(self.msg1).strip()

    def http_error_code(self, registered: Collection[str]) -> str:
        """200이 아닌 응답의 코드(문자열이 아닌 값은 그 텍스트가 등록 코드일 때만).

        ``str()``이 던지는 예외는 그대로 나간다 — 호출자가 본문 해석의 실패로 다룬다.
        """
        if not self.msg_cd_is_text and str(self.msg_cd) in registered:
            return str(self.msg_cd)
        return self.code
