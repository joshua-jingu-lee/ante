"""KIS 응답 본문의 필드를 한 입구에서 읽는 모델.

공통 필드(결과 코드·메시지 코드·메시지), 신규 주문의 출력, 연속 조회, 토큰, 접속키.
"""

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


@dataclass(frozen=True, slots=True, eq=False)
class KISOrderOutput:
    """신규 주문 응답의 ``output``에서 읽은 주문번호와 거래소 조직번호.

    ``output``이 객체가 아니면 두 값 모두 ``None``이다. 값의 타입은 본문 그대로다.
    """

    odno: Any
    orgno: Any

    @classmethod
    def from_body(cls, body: dict[str, Any]) -> KISOrderOutput:
        """응답 본문의 ``output``에서 ``ODNO``·``KRX_FWDG_ORD_ORGNO``를 읽는다."""
        output = body.get("output")
        if not isinstance(output, dict):
            return cls(odno=None, orgno=None)
        return cls(odno=output.get("ODNO"), orgno=output.get("KRX_FWDG_ORD_ORGNO"))

    @property
    def order_id(self) -> str | None:
        """비어 있지 않은 문자열인 주문번호, 아니면 ``None``."""
        if isinstance(self.odno, str) and self.odno:
            return self.odno
        return None


@dataclass(frozen=True, slots=True, eq=False)
class KISPage:
    """연속 조회의 한 쪽의 행과 연속 키의 원값.

    ``rows``는 행의 원값이 거짓이면 ``[]``이고, 연속 키는 키가 없으면 ``""``이다.
    연속 키의 문자열 변환은 ``next_fk``·``next_nk``를 읽을 때 한다.
    """

    rows: Any
    fk: Any
    nk: Any

    @classmethod
    def from_body(cls, body: dict[str, Any], row_key: str) -> KISPage:
        """응답 본문에서 ``row_key``의 행과 두 연속 키를 읽는다."""
        return cls(
            rows=body.get(row_key) or [],
            fk=body.get("ctx_area_fk100", ""),
            nk=body.get("ctx_area_nk100", ""),
        )

    @property
    def next_fk(self) -> str:
        """``ctx_area_fk100``의 문자열의 앞뒤 공백을 걷은 값(거짓이면 ``""``)."""
        return str(self.fk or "").strip()

    @property
    def next_nk(self) -> str:
        """``ctx_area_nk100``의 문자열의 앞뒤 공백을 걷은 값(거짓이면 ``""``)."""
        return str(self.nk or "").strip()


@dataclass(frozen=True, slots=True, eq=False)
class KISTokenResponse:
    """토큰 발급 응답의 접근 토큰과 오류 코드의 원값.

    본문이 객체가 아니면 세 값 모두 ``None``이다.
    """

    access_token: Any
    msg_cd: Any
    error_code: Any

    @classmethod
    def from_payload(cls, raw: object) -> KISTokenResponse:
        """해석한 본문에서 ``access_token``·``msg_cd``·``error_code``를 읽는다."""
        if not isinstance(raw, dict):
            return cls(access_token=None, msg_cd=None, error_code=None)
        return cls(
            access_token=raw.get("access_token"),
            msg_cd=raw.get("msg_cd"),
            error_code=raw.get("error_code"),
        )

    @property
    def token(self) -> str | None:
        """비어 있지 않은 문자열인 접근 토큰, 아니면 ``None``."""
        if isinstance(self.access_token, str) and self.access_token:
            return self.access_token
        return None

    @property
    def code(self) -> str:
        """문자열인 ``msg_cd``, 비면 문자열인 ``error_code``, 아니면 빈 문자열."""
        return text_or_empty(self.msg_cd) or text_or_empty(self.error_code)


@dataclass(frozen=True, slots=True, eq=False)
class KISApprovalResponse:
    """웹소켓 접속키 발급 응답의 접속키의 원값(본문이 객체가 아니면 ``None``)."""

    approval_key: Any

    @classmethod
    def from_payload(cls, raw: object) -> KISApprovalResponse:
        """해석한 본문에서 ``approval_key``를 읽는다."""
        if not isinstance(raw, dict):
            return cls(approval_key=None)
        return cls(approval_key=raw.get("approval_key"))

    @property
    def key(self) -> str | None:
        """비어 있지 않은 문자열인 접속키, 아니면 ``None``."""
        if isinstance(self.approval_key, str) and self.approval_key:
            return self.approval_key
        return None
