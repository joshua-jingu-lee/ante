"""KIS 응답 본문의 필드를 한 입구에서 읽는 모델.

공통 필드·신규 주문·연속 조회·토큰·잔고·보유·매수 가능·현재가·봉·주문·체결."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from ante.broker.models import LivingOrder
from ante.core.fill_report import known_amount, order_number_key
from ante.core.price import is_valid_price

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

MALFORMED_OUTPUT = "응답의 출력을 해석하지 못했다"
_KST = timezone(timedelta(hours=9))
_KOREA_AHEAD = (timedelta(hours=13), timedelta(hours=14))
_STAMP = re.compile(r"[0-9]{14}")
_VOLUME_END = 2**63
_LOANS = frozenset(
    "00 01 03 05 06 10 11 12 13 14 15 16 31 41 42 43 44 82 91 92 93".split()
)
"""해외 잔고의 대출의 유형. 대주(07, 09)와 뜻을 모르는 81과 94는 없다."""

CURSOR_PRESENT = "있음"
CURSOR_ABSENT = "없음"
CURSOR_NOT_TEXT = "문자열 아님"

_NOTHING_CODES = frozenset({"KIOK0560", "70070000"})


def text_or_empty(value: object) -> str:
    """응답의 코드·메시지 필드가 문자열이면 그 값, 아니면 빈 문자열."""
    return value if isinstance(value, str) else ""


def _malformed() -> json.JSONDecodeError:
    """해석할 수 없는 응답과 같은 오류(고정 문구 — 응답의 값을 싣지 않는다)."""
    return json.JSONDecodeError(MALFORMED_OUTPUT, "", 0)


def _finite_amount(value: Any) -> float | None:
    """유한한 수로 읽히면 그 값, 못 읽으면 ``None``(불리언·배열·객체는 해석 오류)."""
    if isinstance(value, (bool, list, dict)):
        raise _malformed()
    try:
        amount = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return amount if math.isfinite(amount) else None


def _required_amount(value: Any) -> float:
    """유한한 수로 읽히는 값(못 읽거나 타입이 다르면 해석 오류)."""
    amount = _finite_amount(value)
    if amount is None:
        raise _malformed()
    return amount


def _amount_or_zero(value: Any) -> float:
    """유한한 수로 읽히면 그 값, 못 읽으면 0.0(불리언·배열·객체는 해석 오류)."""
    amount = _finite_amount(value)
    return 0.0 if amount is None else amount


def _amount_from_zero(value: Any) -> float:
    """음수가 아닌 유한한 수(아니면 해석 오류)."""
    amount = _required_amount(value)
    if amount < 0:
        raise _malformed()
    return amount


def finite_total(amounts: Iterable[float]) -> float:
    """유한한 합(차례와 무관하다). 유한하지 않으면 해석 오류다."""
    try:
        return _required_amount(math.fsum(amounts))
    except (OverflowError, ValueError):
        raise _malformed() from None


def _amount_or_none(value: Any) -> float | None:
    """유한한 수로 읽히면 그 값, 아니면(타입이 다른 값 포함) ``None``."""
    if isinstance(value, (bool, list, dict)):
        return None
    return _finite_amount(value)


def _any_amount(value: Any) -> float:
    """음수와 유한하지 않은 수까지 읽은 값(수로 읽히지 않으면 해석 오류)."""
    if isinstance(value, (bool, list, dict)):
        raise _malformed()
    try:
        return float(value)
    except OverflowError:
        return math.inf
    except (TypeError, ValueError):
        raise _malformed() from None


def _any_amount_or_zero(value: Any) -> float:
    """없거나 null이거나 빈 글이면 0.0, 그 밖은 ``_any_amount``."""
    return 0.0 if value is None or value == "" else _any_amount(value)


def _text_or_blank(value: object) -> str:
    """문자열이면 그 값, ``null`` 이면 빈 글, 그 밖은 해석 오류."""
    return "" if value is None else _text(value)


def _text_or_unread(value: object) -> str | None:
    """앞뒤 공백을 걷은 글. 글이 아니면 모름(``None``)."""
    return value.strip() if isinstance(value, str) else None


def _amount_or_unread(value: Any) -> float | None:
    """유한한 수. 없거나 null·빈 글이거나 유한하지 않으면 모름, 그 밖은 해석 오류."""
    if value is None or value == "":
        return None
    amount = _any_amount(value)
    return amount if math.isfinite(amount) else None


def _cancelled(flag: Any, *quantities: Any) -> bool | None:
    """취소의 표시. 참의 근거가 없고 세 칸을 모두 읽지 못하면 ``None``(모름)."""
    mark = text_or_empty(flag).strip()
    amounts = [a for a in map(_amount_or_none, quantities) if a is not None]
    if mark == "Y" or any(amount > 0 for amount in amounts):
        return True
    return False if mark or amounts else None


def _text(value: object) -> str:
    """문자열이면 그 값, 아니면 해석 오류."""
    if not isinstance(value, str):
        raise _malformed()
    return value


def _cursor(value: Any) -> str:
    """연속 키의 공백을 걷은 값(거짓이면 ``""``, 문자열이 아닌 참은 해석 오류)."""
    if not value:
        return ""
    if not isinstance(value, str):
        raise _malformed()
    return value.strip()


def _cursor_state(value: Any) -> str:
    """연속 키의 상태(값은 싣지 않는다)."""
    if value and not isinstance(value, str):
        return CURSOR_NOT_TEXT
    return CURSOR_PRESENT if _cursor(value) else CURSOR_ABSENT


def _require_listed(answered: object, listed: str) -> None:
    """``rsym``이 채워져 있으면 첫 글자를 뺀 나머지가 물은 종목이어야 한다."""
    symbol = _text(answered).strip()
    if symbol and symbol[1:] != listed:
        raise _malformed()


def _stamp(day: object, time: object) -> datetime:
    """8자리의 날짜와 6자리의 시각(다른 글이거나 없는 날이면 해석 오류)."""
    text = _text(day) + _text(time)
    if len(_text(day)) != 8 or not _STAMP.fullmatch(text):
        raise _malformed()
    try:
        return datetime.strptime(text, "%Y%m%d%H%M%S")
    except ValueError:
        raise _malformed() from None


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
    """신규 주문 응답의 ``output``에서 읽은 주문번호와 거래소 조직번호와 주문시각.

    ``output``이 객체가 아니면 모두 ``None``이다. 값의 타입은 본문 그대로다.
    """

    odno: Any
    orgno: Any
    ord_tmd: Any

    @classmethod
    def from_body(cls, body: dict[str, Any]) -> KISOrderOutput:
        """응답 본문의 ``output``에서 번호와 조직번호와 ``ORD_TMD``를 읽는다."""
        output = body.get("output")
        if not isinstance(output, dict):
            return cls(odno=None, orgno=None, ord_tmd=None)
        return cls(
            odno=output.get("ODNO"),
            orgno=output.get("KRX_FWDG_ORD_ORGNO"),
            ord_tmd=output.get("ORD_TMD"),
        )

    @property
    def order_id(self) -> str | None:
        """비어 있지 않은 문자열인 주문번호, 아니면 ``None``."""
        if isinstance(self.odno, str) and self.odno:
            return self.odno
        return None

    @property
    def exchange_orgno(self) -> str | None:
        """비어 있지 않은 문자열인 거래소 조직번호, 아니면 ``None``."""
        if isinstance(self.orgno, str) and self.orgno:
            return self.orgno
        return None

    @property
    def order_time(self) -> str:
        """주문시각의 원문. 글이 아니면 빈 글이다."""
        return self.ord_tmd if isinstance(self.ord_tmd, str) else ""


@dataclass(frozen=True, slots=True, eq=False)
class KISPage:
    """연속 조회의 한 쪽의 행과 연속 키와 ``msg_cd``의 원값.

    ``rows``는 행의 원값이 거짓이면 ``[]``이고 ``listed``는 행의 자리가 있었는지다.
    연속 키는 키가 없으면 ``""``이다. 행의 원값이 배열이 아닌 참인 값이면 해석 오류
    (``json.JSONDecodeError``)다 — ``object_row``가 참이면 객체는 한 행이다.
    ``next_fk``·``next_nk``는 문자열이 아닌 참인 값이면 읽을 때 해석 오류다.
    ``cursor_states``로 먼저 가른다.
    """

    rows: list[Any]
    listed: bool
    fk: Any
    nk: Any
    msg_cd: Any

    @classmethod
    def from_body(
        cls,
        body: dict[str, Any],
        row_key: str,
        *,
        cursor_suffix: Literal["100", "200"],
        object_row: bool,
    ) -> KISPage:
        """응답 본문에서 ``row_key``의 행과 접미사가 붙은 두 연속 키를 읽는다."""
        fk_key = f"ctx_area_fk{cursor_suffix}"
        nk_key = f"ctx_area_nk{cursor_suffix}"
        raw = body.get(row_key)
        rows = raw or []
        if object_row and isinstance(rows, dict):
            rows = [rows]
        if not isinstance(rows, list):
            raise _malformed()
        return cls(
            rows=rows,
            listed=bool(rows) or isinstance(raw, list),
            fk=body.get(fk_key, ""),
            nk=body.get(nk_key, ""),
            msg_cd=body.get("msg_cd"),
        )

    @property
    def unlisted(self) -> bool:
        """행의 자리가 없고 조회할 내용이 없다는 코드도 없는지."""
        code = text_or_empty(self.msg_cd)
        return not self.listed and code not in _NOTHING_CODES

    @property
    def shown_code(self) -> str:
        """오류의 글에 실을 ``msg_cd``(영문 대문자와 숫자가 아니면 싣지 않는다)."""
        if self.msg_cd is None:
            return "없음"
        code = text_or_empty(self.msg_cd)
        return code if re.fullmatch("[A-Z0-9]+", code) else "읽지 못함"

    @property
    def cursor_states(self) -> tuple[str, str]:
        """두 연속 키가 저마다 있음인지, 없음인지, 문자열 아님인지."""
        return _cursor_state(self.fk), _cursor_state(self.nk)

    @property
    def next_fk(self) -> str:
        """앞의 연속 키의 앞뒤 공백을 걷은 값(거짓이면 ``""``)."""
        return _cursor(self.fk)

    @property
    def next_nk(self) -> str:
        """뒤의 연속 키의 앞뒤 공백을 걷은 값(거짓이면 ``""``)."""
        return _cursor(self.nk)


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
class KISBalanceSummary:
    """잔고 조회의 계좌의 합계(``output2``의 첫 원소).

    없는 금액은 0이다. 자리가 첫 원소가 객체인 배열이 아니거나(없음·빈 배열 포함)
    금액이 유한한 수로 읽히지 않으면 해석 오류(``json.JSONDecodeError``)다.
    ``cash_d2``만 읽지 못하면 ``None``이다.
    """

    cash: float
    cash_d2: float | None
    total_assets: float
    purchase_amount: float
    eval_amount: float
    total_profit_loss: float
    substitute_amount: float

    @classmethod
    def from_body(cls, body: dict[str, Any]) -> KISBalanceSummary:
        """응답 본문의 ``output2``의 첫 원소에서 합계의 금액을 읽는다."""
        output2 = body.get("output2")
        if (
            not isinstance(output2, list)
            or not output2
            or not isinstance(output2[0], dict)
        ):
            raise _malformed()
        info: dict[str, Any] = output2[0]
        return cls(
            cash=_required_amount(info.get("dnca_tot_amt", 0)),
            cash_d2=_amount_or_none(info.get("prvs_rcdl_excc_amt")),
            total_assets=_required_amount(info.get("tot_evlu_amt", 0)),
            purchase_amount=_required_amount(info.get("pchs_amt_smtl_amt", 0)),
            eval_amount=_required_amount(info.get("evlu_amt_smtl_amt", 0)),
            total_profit_loss=_required_amount(info.get("evlu_pfls_smtl_amt", 0)),
            substitute_amount=_required_amount(info.get("psbl_sbst_amt", 0)),
        )


@dataclass(frozen=True, slots=True, eq=False)
class KISHolding:
    """잔고 조회의 보유 종목의 행 하나.

    행이 객체가 아니거나, 수량·금액이 유한한 수로 읽히지 않거나, 종목 코드가 비어
    있지 않은 문자열이 아니면 해석 오류(``json.JSONDecodeError``)다. 없는 수량·금액은
    0이고 ``name``은 본문 그대로(없으면 ``""``)다.
    """

    symbol: str
    name: Any
    quantity: float
    avg_price: float
    current_price: float
    eval_amount: float
    profit_loss: float
    profit_loss_rate: float

    @classmethod
    def from_row(cls, row: object) -> KISHolding | None:
        """행 하나를 읽는다(수량이 0 이하면 다른 필드를 읽지 않고 ``None``)."""
        if not isinstance(row, dict):
            raise _malformed()
        quantity = _required_amount(row.get("hldg_qty", 0))
        if quantity <= 0:
            return None
        symbol = row.get("pdno")
        if not isinstance(symbol, str) or not symbol:
            raise _malformed()
        return cls(
            symbol=symbol,
            name=row.get("prdt_name", ""),
            quantity=quantity,
            avg_price=_required_amount(row.get("pchs_avg_pric", 0)),
            current_price=_required_amount(row.get("prpr", 0)),
            eval_amount=_required_amount(row.get("evlu_amt", 0)),
            profit_loss=_required_amount(row.get("evlu_pfls_amt", 0)),
            profit_loss_rate=_required_amount(row.get("evlu_erng_rt", 0)),
        )


@dataclass(frozen=True, slots=True)
class KISClosedHolding:
    """수량이 0이라고 밝힌 보유의 행(당일에 모두 판 종목)."""

    symbol: str

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> KISClosedHolding | None:
        """수량의 칸이 없거나 비었거나 0이 아니면, 또는 종목이 없으면 ``None``."""
        quantity, symbol = row.get("hldg_qty"), row.get("pdno")
        if quantity in (None, "") or _required_amount(quantity) != 0:
            return None
        return cls(symbol) if isinstance(symbol, str) and symbol else None


@dataclass(frozen=True, slots=True, eq=False)
class KISBuyable:
    """매수 가능 조회의 ``output``.

    자리가 거짓이면 모두 0이다. 읽지 못하는 값(없음·null·숫자 아님·유한하지 않음)은
    0이고, 미수 미사용 매수 가능 금액만 주문 가능 현금으로 폴백한다. 자리가 객체가
    아니거나 값이 불리언·배열·객체면 해석 오류(``json.JSONDecodeError``)다.
    """

    order_buyable_amount: float
    max_buyable_amount: float
    order_cash: float
    order_buyable_qty: float
    max_buyable_qty: float

    @classmethod
    def from_body(cls, body: dict[str, Any]) -> KISBuyable:
        """응답 본문의 ``output``에서 매수 가능 금액·수량을 읽는다."""
        output = body.get("output") or {}
        if not isinstance(output, dict):
            raise _malformed()
        primary = _finite_amount(output.get("nrcvb_buy_amt"))
        order_cash = _amount_or_zero(output.get("ord_psbl_cash"))
        return cls(
            order_buyable_amount=order_cash if primary is None else primary,
            max_buyable_amount=_amount_or_zero(output.get("max_buy_amt")),
            order_cash=order_cash,
            order_buyable_qty=_amount_or_zero(output.get("nrcvb_buy_qty")),
            max_buyable_qty=_amount_or_zero(output.get("max_buy_qty")),
        )


@dataclass(frozen=True, slots=True, eq=False)
class KISPrice:
    """현재가 조회의 ``output``의 현재가.

    자리가 객체가 아니거나 ``stck_prpr``가 유한한 수로 읽히지 않으면(없음 포함)
    해석 오류(``json.JSONDecodeError``)다.
    """

    price: float

    @classmethod
    def from_body(cls, body: dict[str, Any]) -> KISPrice:
        """응답 본문의 ``output``에서 ``stck_prpr``를 읽는다."""
        output = body.get("output")
        if not isinstance(output, dict):
            raise _malformed()
        return cls(price=_required_amount(output.get("stck_prpr")))


@dataclass(frozen=True, slots=True, eq=False)
class KISOverseasPrice:
    """해외 현재가 조회의 ``output``의 현재가.

    자리가 객체가 아니거나 ``last``가 유한한 양수로 읽히지 않으면 해석 오류
    (``json.JSONDecodeError``)다. ``rsym``이 채워져 있는데 첫 글자를 뺀 나머지가
    물은 종목(거래소 코드와 증권사의 원문을 이은 글)이 아니거나, 글이 아니어도 같다.
    """

    price: float

    @classmethod
    def from_body(cls, body: dict[str, Any], listed: str) -> KISOverseasPrice:
        """응답 본문의 ``output``에서 ``rsym``과 ``last``를 읽는다."""
        output = body.get("output")
        if not isinstance(output, dict):
            raise _malformed()
        _require_listed(output.get("rsym", ""), listed)
        price = _required_amount(output.get("last"))
        if not is_valid_price(price):
            raise _malformed()
        return cls(price=price)


def _dollars(value: object) -> str:
    """``USD`` 인 통화의 코드(아니면 해석 오류)."""
    if value != "USD":
        raise _malformed()
    return "USD"


class KISOverseasPlace(NamedTuple):
    """주문용 거래소 코드와 증권사의 종목의 원문."""

    exchange: str
    broker_symbol: str

    @classmethod
    def from_row(cls, row: object) -> KISOverseasPlace:
        """보유의 행의 세 칸만 읽는다. 읽히지 않는 칸은 빈 글이고 예외가 없다.

        수량이 0으로 읽히는 행은 보유가 아니라 종목이 빈 글이다. 못 읽으면 보유로 본다.
        """
        given = row if isinstance(row, dict) else {}
        exchange, symbol = given.get("ovrs_excg_cd"), given.get("ovrs_pdno")
        if _amount_or_none(given.get("ovrs_cblc_qty")) == 0:
            symbol = None
        return cls(text_or_empty(exchange), text_or_empty(symbol))


@dataclass(frozen=True, slots=True, eq=False)
class KISOverseasHolding:
    """해외 잔고 조회의 보유의 행 하나, 또는 한 종목의 행을 합친 것.

    ``broker_symbol``은 증권사의 원문이고 ``loan``은 대출의 유형과 실행일과
    만기일(두 날짜는 앞뒤 공백을 걷은 글)이다.
    행이 객체가 아니거나, 달러가 아니거나, 받지 않는 대출이거나, 칸이 없거나
    읽히지 않거나, 손익과 손익률이 아닌 수가 음수면 해석 오류
    (``json.JSONDecodeError``)다.
    """

    broker_symbol: str
    exchange: str
    loan: tuple[str, str, str]
    name: str
    quantity: float
    avg_price: float
    current_price: float
    purchase_amount: float
    eval_amount: float
    profit_loss: float
    profit_loss_rate: float

    @classmethod
    def from_row(cls, row: object, asked: Collection[str]) -> KISOverseasHolding | None:
        """행 하나를 읽는다(수량이 0이면 다른 필드를 읽지 않고 ``None``).

        거래소가 물은 거래소(``asked``)의 하나가 아니면 해석 오류다.
        """
        if not isinstance(row, dict):
            raise _malformed()
        quantity = _amount_from_zero(row.get("ovrs_cblc_qty"))
        if quantity == 0:
            return None
        _dollars(row.get("tr_crcy_cd"))
        exchange = _text(row.get("ovrs_excg_cd"))
        loan_type = _text(row.get("loan_type_cd"))
        if exchange not in asked or loan_type not in _LOANS:
            raise _malformed()
        return cls(
            broker_symbol=_text(row.get("ovrs_pdno")),
            exchange=exchange,
            loan=(
                loan_type,
                _text(row.get("loan_dt")).strip(),
                _text(row.get("expd_dt")).strip(),
            ),
            name=text_or_empty(row.get("ovrs_item_name")),
            quantity=quantity,
            avg_price=_amount_from_zero(row.get("pchs_avg_pric")),
            current_price=_amount_from_zero(row.get("now_pric2")),
            purchase_amount=_amount_from_zero(row.get("frcr_pchs_amt1")),
            eval_amount=_amount_from_zero(row.get("ovrs_stck_evlu_amt")),
            profit_loss=_required_amount(row.get("frcr_evlu_pfls_amt")),
            profit_loss_rate=_required_amount(row.get("evlu_pfls_rt")),
        )

    @classmethod
    def merged(cls, rows: list[KISOverseasHolding]) -> KISOverseasHolding:
        """Ante의 표기가 같은 행들을 한 행으로 합친다(하나면 그대로다).

        원문이나 거래소가 다른 행이 섞였거나 대출의 세 칸까지 같은 행이 둘이면 해석
        오류다. 이름과 현재가와 대출은 뒤에 온 행의 것이다.
        """
        places = {(row.broker_symbol, row.exchange) for row in rows}
        if len(places) != 1 or len({row.loan for row in rows}) != len(rows):
            raise _malformed()
        last = rows[-1]
        if len(rows) == 1:
            return last
        quantity = finite_total(row.quantity for row in rows)
        cost = finite_total(row.quantity * row.avg_price for row in rows)
        bought = finite_total(row.purchase_amount for row in rows)
        gained = finite_total(row.profit_loss for row in rows)
        return replace(
            last,
            quantity=quantity,
            avg_price=_required_amount(cost / quantity),
            purchase_amount=bought,
            eval_amount=finite_total(row.eval_amount for row in rows),
            profit_loss=gained,
            profit_loss_rate=_required_amount(gained / bought * 100) if bought else 0.0,
        )


@dataclass(frozen=True, slots=True, eq=False)
class KISOverseasBuyable:
    """해외 매수 가능 금액 조회의 ``output``의 외화의 금액과 수량과 확인한 통화.

    자리가 객체가 아니거나, 통화가 ``USD``가 아니거나, 둘이 유한한 수로 읽히지 않으면
    해석 오류(``json.JSONDecodeError``)다. 0과 음수는 그대로다.
    """

    currency: str
    amount: float
    quantity: float

    @classmethod
    def from_body(cls, body: dict[str, Any]) -> KISOverseasBuyable:
        """응답 본문의 ``output``에서 통화와 외화의 주문 가능 금액과 수량을 읽는다."""
        output = body.get("output")
        if not isinstance(output, dict):
            raise _malformed()
        return cls(
            currency=_dollars(output.get("tr_crcy_cd")),
            amount=_required_amount(output.get("ovrs_ord_psbl_amt")),
            quantity=_required_amount(output.get("max_ord_psbl_qty")),
        )


@dataclass(frozen=True, slots=True, eq=False)
class KISOverseasOrderRow:
    """해외 체결 내역이나 미체결의 ``output``의 행 하나.

    ``order_date``는 현지 주문일이고 ``dollars``는 통화가 비었거나 ``USD``인지다.
    주문번호와 종목과 ``order_time``은 증권사의 원문이고 종목은 앞뒤 공백을 걷는다.
    ``status``와 ``reject_reason``은 글이 아니면, ``revises``는 구분이나 원주문번호의
    칸이 없으면 모름(``None``)이다. 음수와 유한하지 않은 수도 값으로 읽는다. 행이
    객체가 아니거나, 주문번호가 비었거나, 날짜가 없는 날이거나, 있어야 하는 칸이
    없거나, 그 밖의 읽는 칸의 형이 다르면 해석 오류(``json.JSONDecodeError``)다.
    """

    order_id: str
    order_date: str
    order_time: str
    original_order_id: str
    broker_symbol: str
    exchange: str
    dollars: bool
    side_code: str
    cancels: bool
    revises: bool | None
    status: str | None
    reject_reason: str | None
    quantity: float
    filled_quantity: float
    remaining_quantity: float
    filled_amount: float
    fill_price: float
    order_price: float

    @classmethod
    def from_row(cls, row: object) -> KISOverseasOrderRow | None:
        """행 하나를 읽는다(식별 칸이 모두 비고 수량이 비었거나 0이면 ``None``)."""
        if not isinstance(row, dict):
            raise _malformed()
        order_id = _text(row.get("odno"))
        order_date = _text(row.get("ord_dt"))
        symbol = _text(row.get("pdno")).strip()
        side_code = _text(row.get("sll_buy_dvsn_cd"))
        counts = [row.get("ft_ord_qty"), row.get("ft_ccld_qty"), row.get("nccs_qty")]
        if not order_id.strip():
            named = order_date.strip() or symbol or side_code.strip()
            if named or any(c != "" and _any_amount(c) != 0 for c in counts):
                raise _malformed()
            return None
        _stamp(order_date, "000000")
        quantity, filled, remaining = map(_any_amount, counts)
        read = (row.get("rvse_cncl_dvsn", ""), row.get("rvse_cncl_dvsn_cd", ""))
        kinds = [_text(kind).strip() for kind in read]
        told = {"rvse_cncl_dvsn", "rvse_cncl_dvsn_cd"} & row.keys()
        return cls(
            order_id=order_id,
            order_date=order_date,
            order_time=_text(row.get("ord_tmd", "")),
            original_order_id=_text(row.get("orgn_odno", "")),
            broker_symbol=symbol,
            exchange=_text(row.get("ovrs_excg_cd", "")).strip(),
            dollars=_text(row.get("tr_crcy_cd", "")).strip() in ("", "USD"),
            side_code=side_code,
            cancels="02" in kinds,
            revises="01" in kinds if told and "orgn_odno" in row else None,
            status=_text_or_unread(row.get("prcs_stat_name")),
            reject_reason=_text_or_unread(row.get("rjct_rson")),
            quantity=quantity,
            filled_quantity=filled,
            remaining_quantity=remaining,
            filled_amount=_any_amount_or_zero(row.get("ft_ccld_amt3")),
            fill_price=_any_amount_or_zero(row.get("ft_ccld_unpr3")),
            order_price=_any_amount_or_zero(row.get("ft_ord_unpr3")),
        )

    @property
    def price(self) -> float:
        """체결이 있으면 금액을 수량으로 나눈 값이나 체결 단가, 없으면 주문가."""
        if not self.filled_quantity > 0:
            return self.order_price
        if self.filled_amount == 0:
            return self.fill_price
        return self.filled_amount / self.filled_quantity

    @property
    def is_countable(self) -> bool:
        """수가 모두(셈한 체결가까지) 음수가 아니고 유한한지."""
        numbers = (
            self.quantity,
            self.filled_quantity,
            self.remaining_quantity,
            self.filled_amount,
            self.fill_price,
            self.order_price,
            self.price,
        )
        return all(math.isfinite(number) and number >= 0 for number in numbers)

    @property
    def adds_up(self) -> bool:
        """체결과 미체결의 합이 주문 수량인지."""
        return self.filled_quantity + self.remaining_quantity == self.quantity


@dataclass(frozen=True, slots=True, eq=False)
class KISOverseasBar:
    """해외 봉의 행 하나. 시각은 일봉이면 현지 날짜의 00:00 UTC, 분봉이면 시작의 UTC.

    ``cursor``는 이 봉을 기준으로 다시 물을 때의 글(일봉은 날짜, 분봉은 현지 날짜와
    시각)이다. 행의 꼴과 값이 규칙을 어기면 해석 오류(``json.JSONDecodeError``)다.
    """

    timestamp: datetime
    cursor: str
    open: float
    high: float
    low: float
    close: float
    volume: int

    @classmethod
    def from_row(cls, row: object, *, minutes: bool) -> KISOverseasBar | None:
        """행 하나를 읽는다(쓰는 칸이 모두 빈 글이면 ``None``)."""
        if not isinstance(row, dict):
            raise _malformed()
        clock = ("xymd", "xhms", "kymd", "khms") if minutes else ("xymd",)
        last = ("last", "evol") if minutes else ("clos", "tvol")
        moments = [row.get(key) for key in clock]
        amounts = [row.get(key) for key in ("open", "high", "low", *last)]
        if all(value == "" for value in moments + amounts):
            return None
        if minutes:
            local, korea = _stamp(*moments[:2]), _stamp(*moments[2:])
            if korea - local not in _KOREA_AHEAD:
                raise _malformed()
            timestamp = korea.replace(tzinfo=_KST).astimezone(UTC)
        else:
            timestamp = _stamp(moments[0], "000000").replace(tzinfo=UTC)
        opened, high, low, close, volume = map(_required_amount, amounts)
        least = min(opened, high, low, close)
        traded = close > 0 and (least > 0 or (volume == 0 and least == 0))
        empty = opened == high == low == close == volume == 0
        counted = 0 <= volume < _VOLUME_END and volume.is_integer()
        if not counted or not (traded or empty):
            raise _malformed()
        return cls(
            timestamp=timestamp,
            cursor="".join(map(_text, moments[:2])),
            open=opened,
            high=high,
            low=low,
            close=close,
            volume=int(volume),
        )

    @property
    def is_bar(self) -> bool:
        """거래량과 네 가격이 모두 0인 행이 아닌지."""
        return self.close > 0


@dataclass(frozen=True, slots=True, eq=False)
class KISOverseasBars:
    """해외 일봉이나 분봉의 한 쪽. 시각이 있는 행 전부의 오름차순이다.

    ``output2``가 배열이 아니거나(없음 포함), 행이 있는데 ``output1``이 객체가
    아니거나 다른 종목의 것이거나, 시각이 같은 행이 둘이면 해석 오류
    (``json.JSONDecodeError``)다.
    """

    rows: list[KISOverseasBar]

    @classmethod
    def from_body(
        cls, body: dict[str, Any], listed: str, *, minutes: bool
    ) -> KISOverseasBars:
        """응답 본문의 ``output1``의 종목과 ``output2``의 행을 읽는다."""
        rows = body.get("output2")
        if not isinstance(rows, list):
            raise _malformed()
        if not rows:
            return cls(rows=[])
        head = body.get("output1")
        if not isinstance(head, dict):
            raise _malformed()
        _require_listed(head.get("rsym", ""), listed)
        read = [KISOverseasBar.from_row(row, minutes=minutes) for row in rows]
        known = [bar for bar in read if bar is not None]
        if len({bar.timestamp for bar in known}) != len(known):
            raise _malformed()
        return cls(rows=sorted(known, key=lambda bar: bar.timestamp))

    def before(
        self, asked: KISOverseasBar | None, *, again: bool
    ) -> list[KISOverseasBar]:
        """물은 기준보다 앞의 행. 기준이 없으면(첫 쪽) 전부다.

        기준보다 뒤의 행이 있으면 기준이 먹지 않은 것이고, ``again``인데 기준의 행이
        다시 오지 않으면 이어지지 않은 것이다. 둘 다 해석 오류다.
        """
        if asked is None:
            return self.rows
        times = {bar.timestamp for bar in self.rows}
        if any(at > asked.timestamp for at in times):
            raise _malformed()
        if again and asked.timestamp not in times:
            raise _malformed()
        return [bar for bar in self.rows if bar.timestamp < asked.timestamp]


def require_one_bar_each(bars: list[KISOverseasBar], minutes: int) -> None:
    """같은 구간(UTC 시각을 주기로 나눈 몫)의 봉이 둘이면 해석 오류."""
    spans = {int(bar.timestamp.timestamp()) // (minutes * 60) for bar in bars}
    if len(spans) != len(bars):
        raise _malformed()


class KISLivingRow:
    """``inquire-psbl-rvsecncl`` 의 행을 살아 있는 주문으로 읽는 입구."""

    @staticmethod
    def from_row(row: object) -> LivingOrder | None:
        """살아 있는 주문의 세 칸만 읽는다. 하나라도 읽지 못하면 ``None``."""
        if not isinstance(row, dict):
            return None
        number, original = row.get("odno"), row.get("orgn_odno")
        left = _amount_or_none(row.get("psbl_qty"))
        if not isinstance(number, str) or not isinstance(original, str):
            return None
        if not number or left is None:
            return None
        return LivingOrder(number, original, left)


@dataclass(frozen=True, slots=True, eq=False)
class KISOrderRow:
    """주문의 조회(``inquire-psbl-rvsecncl``)의 ``output``의 행 하나.

    행이 객체가 아니거나, 수량·가격이 유한한 수로 읽히지 않거나, 문자열의 필드가
    문자열이 아니면 해석 오류(``json.JSONDecodeError``)다. 없는 수량·가격은 0,
    없는 문자열은 ``""``이고 없는 주문번호만 ``None``이다. ``prices``가 거짓이면
    가격 둘을 읽지 않고 0으로 둔다.
    """

    order_id: str | None
    symbol: str
    side_code: str
    status_code: str
    quantity: float
    filled_quantity: float
    remaining_quantity: float
    price: float
    avg_price: float

    @classmethod
    def from_row(cls, row: object, *, prices: bool = True) -> KISOrderRow:
        """행 하나의 필드를 읽는다(``prices``가 거짓이면 가격 둘을 빼고)."""
        if not isinstance(row, dict):
            raise _malformed()
        return cls(
            order_id=_text(row["odno"]) if "odno" in row else None,
            symbol=_text(row.get("pdno", "")),
            side_code=_text(row.get("sll_buy_dvsn_cd", "")),
            status_code=_text(row.get("ord_stat_cd", "")),
            quantity=_required_amount(row.get("ord_qty", 0)),
            filled_quantity=_required_amount(row.get("tot_ccld_qty", 0)),
            remaining_quantity=_required_amount(row.get("rmn_qty", 0)),
            price=_required_amount(row.get("ord_unpr", 0)) if prices else 0.0,
            avg_price=_required_amount(row.get("avg_prvs", 0)) if prices else 0.0,
        )


@dataclass(frozen=True, slots=True, eq=False)
class KISFillRow:
    """일별 체결(``inquire-daily-ccld``)의 ``output1``의 행 하나.

    행이 객체가 아니거나, 문자열의 필드가 문자열이 아니거나, 수가 아닌 글이면 해석
    오류(``json.JSONDecodeError``)다. 없거나 null·빈 문자열이거나 유한하지 않은 수는
    모름(``None``), 없는 문자열은 ``""``이다. ``details``가 거짓이면 구분·주문 수량과
    아래의 네 칸을 읽지 않고 빈 값으로 둔다. 그때의 종목과, 원주문번호, 조건 가격,
    거부 수량, 취소의 표시는 못 읽어도 해석 오류가 아니다(``""``나 ``None``).
    """

    order_id: str
    order_date: str
    symbol: str
    side_code: str
    quantity: float | None
    filled_quantity: float | None
    filled_amount: float | None
    avg_price: float | None
    order_price: float | None
    original_order_id: str = ""
    stop_price: float | None = None
    rejected_quantity: float | None = None
    cancelled: bool | None = None

    @classmethod
    def from_row(cls, row: object, *, details: bool = True) -> KISFillRow | None:
        """행 하나를 읽는다. 주문번호가 없고 체결이 0이거나 모두 비었으면 ``None``."""
        if not isinstance(row, dict):
            raise _malformed()
        order_id, filled = _text_or_blank(row.get("odno")), row.get("tot_ccld_qty")
        if not order_id and _amount_or_none(filled) == 0:
            return None
        stop_price = _amount_or_none(row.get("stpm_cndt_pric")) if details else None
        made = cls(
            order_id=order_id,
            order_date=_text_or_blank(row.get("ord_dt")),
            symbol=(_text_or_blank if details else text_or_empty)(row.get("pdno")),
            side_code=_text_or_blank(row.get("sll_buy_dvsn_cd")) if details else "",
            quantity=_amount_or_unread(row.get("ord_qty")) if details else None,
            filled_quantity=_amount_or_unread(filled),
            filled_amount=_amount_or_unread(row.get("tot_ccld_amt")),
            avg_price=_amount_or_unread(row.get("avg_prvs")),
            order_price=_amount_or_unread(row.get("ord_unpr")),
            original_order_id=text_or_empty(row.get("orgn_odno")) if details else "",
            stop_price=stop_price if stop_price and stop_price > 0 else None,
            rejected_quantity=_amount_or_none(row.get("rjct_qty")) if details else None,
            cancelled=_cancelled(
                row.get("cncl_yn"), row.get("cncl_cfrm_qty"), row.get("cnc_cfrm_qty")
            )
            if details
            else None,
        )
        blank = (order_id, made.order_date, made.filled_quantity, made.filled_amount)
        return made if any(v not in ("", None) for v in blank) else None

    @property
    def is_nameless(self) -> bool:
        """누구의 체결인지 모르는 행인지: 주문번호가 없고 체결이 0이 아니거나 모른다."""
        return not order_number_key(self.order_id) and self.filled_quantity != 0

    @property
    def fill_price(self) -> float | None:
        """체결가: 금액을 수량으로 나눈 값, 평균가의 차례. 둘 다 모르면 ``None``."""
        amount = known_amount(self.filled_amount)
        if amount is not None and self.filled_quantity:
            return amount / self.filled_quantity
        return known_amount(self.avg_price)

    @property
    def unread(self) -> tuple[str, ...]:
        """읽지 못한 칸의 이름(반환 dict의 이름이다)."""
        filled = self.filled_quantity
        blank = {
            "filled_quantity": filled is None or filled < 0,
            "price": bool(filled and filled > 0) and self.fill_price is None,
            "timestamp": not self.order_date,
            "symbol": not self.symbol,
            "side": self.side_code not in ("01", "02"),
            "quantity": known_amount(self.quantity) is None,
        }
        return tuple(name for name, missing in blank.items() if missing)

    @property
    def is_whole(self) -> bool:
        """몇 주가 얼마에 체결됐는지(체결이 없으면 0주인지)가 정해진 행인지."""
        return not {"filled_quantity", "price"} & set(self.unread)
