#!/usr/bin/env python3
"""한국투자증권 해외 주식의 실제 응답을 받아 두는 읽기 전용 조회 스크립트 (#3850).

유지관리자가 직접 실행한다. 조회만 부르고 주문과 정정과 취소는 부르지 않는다.
실행하는 법은 ``--help``에 있다. 조회의 표와 응답 칸의 목록의 출처는
한국투자증권 개발자 포털의 명세(2026-12-26)다.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn
from zoneinfo import ZoneInfo

import aiohttp

# ── 부르는 것의 표 ───────────────────────────────────────────────────────────

BASE_URLS: dict[str, str] = {
    "live": "https://openapi.koreainvestment.com:9443",
    "paper": "https://openapivts.koreainvestment.com:29443",
}
TOKEN_PATH = "/oauth2/tokenP"

# 시세 조회의 거래소 코드 → 주문·계좌 조회의 거래소 코드
EXCHANGES: dict[str, str] = {"NAS": "NASD", "NYS": "NYSE", "AMS": "AMEX"}

_ACCOUNT = {"CANO": "{cano}", "ACNT_PRDT_CD": "{product}"}
_QUOTE = {"AUTH": "", "EXCD": "{exchange}", "SYMB": "{symbol}"}
_FIRST_PAGE = {"CTX_AREA_FK200": "", "CTX_AREA_NK200": ""}
_FILLS = {
    **_ACCOUNT,
    "PDNO": "%",
    "ORD_STRT_DT": "{from_date}",
    "ORD_END_DT": "{to_date}",
    "SLL_BUY_DVSN": "00",
    "CCLD_NCCS_DVSN": "00",
    "OVRS_EXCG_CD": "NASD",
    "SORT_SQN": "DS",
    "ORD_DT": "",
    "ORD_GNO_BRNO": "",
    "ODNO": "",
    **_FIRST_PAGE,
}


@dataclass(frozen=True)
class Query:
    """조회 하나. 전송 함수는 경로의 문자열이 아니라 이 행을 받는다."""

    name: str
    label: str
    path: str
    live_tr_id: str
    paper_tr_id: str | None
    params: Mapping[str, str]
    paper_params: Mapping[str, str] | None = None
    account: bool = False
    paged: bool = False
    note: str = ""

    def tr_id(self, env: str) -> str | None:
        return self.live_tr_id if env == "live" else self.paper_tr_id

    def template(self, env: str) -> Mapping[str, str]:
        if env == "paper" and self.paper_params is not None:
            return self.paper_params
        return self.params


QUERIES: tuple[Query, ...] = (
    Query(
        name="price",
        label="현재가",
        path="/uapi/overseas-price/v1/quotations/price",
        live_tr_id="HHDFS00000300",
        paper_tr_id="HHDFS00000300",
        params=_QUOTE,
        note="응답에 시각의 칸이 없다",
    ),
    Query(
        name="asking",
        label="호가",
        path="/uapi/overseas-price/v1/quotations/inquire-asking-price",
        live_tr_id="HHDFS76200100",
        paper_tr_id=None,
        params=_QUOTE,
        note="호가의 시각은 dymd와 dhms",
    ),
    Query(
        name="daily",
        label="일봉",
        path="/uapi/overseas-price/v1/quotations/dailyprice",
        live_tr_id="HHDFS76240000",
        paper_tr_id="HHDFS76240000",
        params={**_QUOTE, "GUBN": "0", "BYMD": "", "MODP": "0"},
        note="수정주가 미반영, 최대 100건을 한 번만 받는다",
    ),
    Query(
        name="minutes",
        label="분봉",
        path="/uapi/overseas-price/v1/quotations/inquire-time-itemchartprice",
        live_tr_id="HHDFS76950200",
        paper_tr_id=None,
        params={
            **_QUOTE,
            "NMIN": "5",
            "PINC": "1",
            "NEXT": "",
            "NREC": "120",
            "FILL": "",
            "KEYB": "",
        },
        note="5분봉, 최대 120건을 한 번만 받는다",
    ),
    Query(
        name="balance",
        label="잔고",
        path="/uapi/overseas-stock/v1/trading/inquire-balance",
        live_tr_id="TTTS3012R",
        paper_tr_id="VTTS3012R",
        params={
            **_ACCOUNT,
            "OVRS_EXCG_CD": "NASD",
            "TR_CRCY_CD": "USD",
            **_FIRST_PAGE,
        },
        account=True,
        paged=True,
        note="NASD는 실전에서는 미국 전체, 모의투자에서는 나스닥만이다",
    ),
    Query(
        name="present-balance",
        label="체결 기준 잔고와 달러 예수금",
        path="/uapi/overseas-stock/v1/trading/inquire-present-balance",
        live_tr_id="CTRP6504R",
        paper_tr_id="VTRP6504R",
        params={
            **_ACCOUNT,
            "WCRC_FRCR_DVSN_CD": "02",
            "NATN_CD": "840",
            "TR_MKET_CD": "00",
            "INQR_DVSN_CD": "00",
        },
        account=True,
        note="첫 응답만 받는다. 모의투자는 output3만 정상이다",
    ),
    Query(
        name="buyable",
        label="매수 가능 금액",
        path="/uapi/overseas-stock/v1/trading/inquire-psamount",
        live_tr_id="TTTS3007R",
        paper_tr_id="VTTS3007R",
        params={
            **_ACCOUNT,
            "OVRS_EXCG_CD": "{account_exchange}",
            "OVRS_ORD_UNPR": "{last}",
            "ITEM_CD": "{symbol}",
        },
        account=True,
        note="단가는 같은 실행에서 받은 price의 last다. price를 함께 골라야 한다",
    ),
    Query(
        name="fills",
        label="체결 내역",
        path="/uapi/overseas-stock/v1/trading/inquire-ccnl",
        live_tr_id="TTTS3035R",
        paper_tr_id="VTTS3035R",
        params=_FILLS,
        paper_params={**_FILLS, "PDNO": "", "OVRS_EXCG_CD": "", "SORT_SQN": ""},
        account=True,
        paged=True,
        note="현지 날짜로 최근 30일",
    ),
    Query(
        name="open-orders",
        label="미체결",
        path="/uapi/overseas-stock/v1/trading/inquire-nccs",
        live_tr_id="TTTS3018R",
        paper_tr_id=None,
        params={
            **_ACCOUNT,
            "OVRS_EXCG_CD": "NASD",
            "SORT_SQN": "DS",
            **_FIRST_PAGE,
        },
        account=True,
        paged=True,
        note="NASD는 미국 전체다",
    ),
)
WATCHABLE = ("price", "asking")

# ── 계좌 조회의 응답에서 값을 남기는 칸 (명세의 응답 칸) ─────────────────────

_COMMON_FIELDS = "rt_cd msg_cd msg1"
RESPONSE_FIELDS: dict[str, frozenset[str]] = {
    name: frozenset(f"{_COMMON_FIELDS} {fields}".split())
    for name, fields in {
        "balance": """
            acnt_prdt_cd cano ctx_area_fk200 ctx_area_nk200 evlu_pfls_rt expd_dt
            frcr_buy_amt_smtl1 frcr_buy_amt_smtl2 frcr_evlu_pfls_amt frcr_pchs_amt1
            loan_dt loan_type_cd now_pric2 ord_psbl_qty output1 output2 ovrs_cblc_qty
            ovrs_excg_cd ovrs_item_name ovrs_pdno ovrs_rlzt_pfls_amt
            ovrs_rlzt_pfls_amt2 ovrs_stck_evlu_amt ovrs_tot_pfls pchs_avg_pric
            prdt_type_cd rlzt_erng_rt tot_evlu_pfls_amt tot_pftrt tr_crcy_cd
        """,
        "present-balance": """
            acpl_cstd_crcy_yn avg_unpr3 bass_exrt buy_crcy_cd buy_mgn_amt cblc_qty13
            ccld_qty_smtl1 cma_evlu_amt crcy_cd crcy_cd_name dncl_amt etc_mgna
            evlu_amt_smtl evlu_amt_smtl_amt evlu_erng_rt1 evlu_pfls_amt2
            evlu_pfls_amt_smtl evlu_pfls_rt1 frcr_buy_amt_smtl frcr_buy_mgn_amt
            frcr_dncl_amt_2 frcr_drwg_psbl_amt_1 frcr_etc_mgna frcr_evlu_amt2
            frcr_evlu_tota frcr_pchs_amt frcr_sll_amt_smtl frcr_use_psbl_amt
            frst_bltn_exrt item_lnkg_excg_cd loan_dt loan_expd_dt loan_rmnd mgna_tota
            natn_kor_name nxdy_frcr_drwg_psbl_amt ord_psbl_qty1 output1 output2 output3
            ovrs_excg_cd ovrs_now_pric1 pchs_amt_smtl pchs_amt_smtl_amt
            pchs_rmnd_wcrc_amt pdno prdt_name prdt_type_cd scts_dvsn_name std_pdno
            thdt_buy_ccld_frcr_amt thdt_buy_ccld_qty1 thdt_sll_ccld_frcr_amt
            thdt_sll_ccld_qty1 tot_asst_amt tot_dncl_amt tot_evlu_pfls_amt
            tot_frcr_cblc_smtl tot_loan_amt tr_mket_name unit_amt ustl_buy_amt_smtl
            ustl_sll_amt_smtl wdrw_psbl_tot_amt
        """,
        "buyable": """
            echm_af_ord_psbl_amt echm_af_ord_psbl_qty exrt frcr_ord_psbl_amt1
            max_ord_psbl_qty ord_psbl_frcr_amt ord_psbl_qty output
            ovrs_max_ord_psbl_qty ovrs_ord_psbl_amt sll_ruse_psbl_amt tr_crcy_cd
        """,
        "fills": """
            ctx_area_fk200 ctx_area_nk200 dmst_ord_dt ft_ccld_amt3 ft_ccld_qty
            ft_ccld_unpr3 ft_ord_qty ft_ord_unpr3 loan_dt loan_type_cd mdia_dvsn_name
            nccs_qty odno ord_dt ord_gno_brno ord_tmd orgn_odno output ovrs_excg_cd
            pdno prcs_stat_name prdt_name rjct_rson rjct_rson_name rvse_cncl_dvsn
            rvse_cncl_dvsn_name sll_buy_dvsn_cd sll_buy_dvsn_cd_name
            splt_buy_attr_name thco_ord_tmd tr_crcy_cd tr_mket_name tr_natn
            tr_natn_name usa_amk_exts_rqst_yn
        """,
        "open-orders": """
            ctx_area_fk200 ctx_area_nk200 ft_ccld_amt3 ft_ccld_qty ft_ccld_unpr3
            ft_ord_qty ft_ord_unpr3 loan_dt loan_type_cd natn_cd natn_kor_name
            nccs_qty odno ord_dt ord_gno_brno ord_tmd orgn_odno output ovrs_excg_cd
            pdno prcs_stat_name prdt_name rjct_rson rjct_rson_name rvse_cncl_dvsn_cd
            rvse_cncl_dvsn_cd_name sll_buy_dvsn_cd sll_buy_dvsn_cd_name
            splt_buy_attr_name tr_crcy_cd tr_mket_name usa_amk_exts_rqst_yn
        """,
    }.items()
}
CONTAINER_FIELDS = frozenset({"output", "output1", "output2", "output3"})
ALWAYS_HIDDEN = frozenset(
    {
        "cano",
        "acnt_prdt_cd",
        "ctx_area_fk200",
        "ctx_area_nk200",
        "approval_key",
        "access_token",
        "authorization",
        "appkey",
        "appsecret",
        "secretkey",
    }
)
KEPT_HEADERS = ("tr_id", "tr_cont", "content-type", "date")

# ── 환경 변수와 상수 ─────────────────────────────────────────────────────────

ENV_APP_KEY = "KIS_PROBE_APP_KEY"
ENV_APP_SECRET = "KIS_PROBE_APP_SECRET"
ENV_ACCOUNT_NO = "KIS_PROBE_ACCOUNT_NO"
ENV_HOLDER_NAME = "KIS_PROBE_HOLDER_NAME"
ENV_VARS: dict[str, str] = {
    ENV_APP_KEY: "앱 키 (필수)",
    ENV_APP_SECRET: "앱 시크릿 (필수)",
    ENV_ACCOUNT_NO: "계좌번호 10자리, 8-2의 꼴도 된다 (계좌 조회를 고를 때 필수)",
    ENV_HOLDER_NAME: "계좌의 이름 (선택, 가림에만 쓴다. 두 글자 이상)",
}

CONFIRM_FLAG = "--server-stopped-or-separate-key"
NEW_YORK = ZoneInfo("America/New_York")
MIN_CALL_GAP_SECONDS = 1.15
TIMEOUT_SECONDS = 10.0
MAX_PAGES = 5
FILLS_DAYS = 30
MIN_INTERVAL_SECONDS = 10
DEFAULT_INTERVAL_SECONDS = 60
MAX_WATCH_MINUTES = 14 * 60
MIN_SECRET_LENGTH = 16
TOKEN_RATE_LIMITED = "EGW00133"
TOKEN_EXPIRED = "EGW00123"
MAX_REPEATED_ERROR_ROUNDS = 5
ANTE_TRANSIENT_CODES = frozenset({"APBK0600", "APBK0601", "APBK0602", "EGW00201"})
SKIP_UNSUPPORTED = "미지원: 모의투자가 지원하지 않는 조회다"
SKIP_NO_LAST = "부르지 않음: 같은 실행에서 받은 price의 last가 없다"
BODY_OMITTED = "JSON 객체가 아니다"
SECRET_LABELS: dict[str, str] = {
    "앱 키": ENV_APP_KEY,
    "앱 시크릿": ENV_APP_SECRET,
    "계좌번호": ENV_ACCOUNT_NO,
    "이름": ENV_HOLDER_NAME,
}

_SYMBOL = re.compile(r"[A-Z][A-Z0-9]{0,9}(?:[./][A-Z]{1,2})?")
_ACCOUNT_NO = re.compile(r"(\d{8})-?(\d{2})", re.ASCII)
_PRICE = re.compile(r"\d{1,23}(?:\.\d{1,8})?", re.ASCII)
_CODE = re.compile(r"[A-Z0-9]{4,10}", re.ASCII)
_FIELD_NAME = re.compile(r"[A-Za-z0-9_.\-]{1,64}", re.ASCII)

_monotonic: Callable[[], float] = time.monotonic
_sleep = asyncio.sleep


def _utcnow() -> datetime:
    return datetime.now(UTC)


class ProbeError(Exception):
    """사용자에게 그대로 보여도 되는 고정된 문구의 실패. 받은 값을 담지 않는다."""

    def __init__(self, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


# ── JSON: 숫자의 원문을 보존한다 ─────────────────────────────────────────────


class RawNumber(str):
    """따옴표 없이 온 숫자의 원문."""

    __slots__ = ()


def _reject_constant(_: str) -> NoReturn:
    raise ValueError("비표준 숫자")


def parse_object(raw: bytes) -> dict[str, Any] | None:
    """본문이 JSON 객체면 돌려주고 아니면 ``None``."""
    try:
        parsed = json.loads(
            raw.decode("utf-8"),
            parse_int=RawNumber,
            parse_float=RawNumber,
            parse_constant=_reject_constant,
        )
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _json_text(value: str) -> str:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(value)
    return json.dumps(value, ensure_ascii=False)


def to_json(value: Any, indent: int | None = None, _level: int = 0) -> str:
    """``RawNumber``를 원문 그대로 쓰는 직렬화."""
    if isinstance(value, RawNumber):
        return str(value)
    if isinstance(value, str):
        return _json_text(value)
    if not isinstance(value, (dict, list)):
        return json.dumps(value)
    if isinstance(value, dict):
        opening, closing = "{", "}"
        items = [
            f"{_json_text(k)}: {to_json(v, indent, _level + 1)}"
            for k, v in value.items()
        ]
    else:
        opening, closing = "[", "]"
        items = [to_json(v, indent, _level + 1) for v in value]
    if not items or indent is None:
        return opening + ", ".join(items) + closing
    pad = "\n" + " " * (indent * (_level + 1))
    end = "\n" + " " * (indent * _level)
    return opening + pad + ("," + pad).join(items) + end + closing


# ── 가림 ─────────────────────────────────────────────────────────────────────


def _char_pattern(char: str) -> str:
    """글자 하나의 원문, JSON으로 이스케이프한 꼴, 퍼센트 인코딩한 꼴."""
    units = char.encode("utf-16-be")
    escaped = "".join(
        rf"\\+u{units[i]:02x}{units[i + 1]:02x}" for i in range(0, len(units), 2)
    )
    percent = "".join(f"%(?:25)*{byte:02X}" for byte in char.encode("utf-8"))
    return rf"(?:\\*{re.escape(char)}|{escaped}|{percent})"


def _join(chars: Iterable[str], gap: str = "") -> str:
    return gap.join(_char_pattern(char) for char in chars)


_SEPARATOR = r"(?:%(?:25)*[0-9A-F]{2}|[^0-9A-Za-z\"\[\]{}]){0,3}?"
_SPACE = r"(?:\s|\+|%(?:25)*20)*"
_SECRET_RUN = r"[0-9A-Za-z+/=._~%\\\-]*"


class Redactor:
    """남길 것을 고르고, 남긴 문자열에서 사람과 키의 값을 찾아 바꾼다."""

    def __init__(self) -> None:
        self._rules: list[tuple[re.Pattern[str], str]] = []

    def _add(self, pattern: str, label: str) -> None:
        self._rules.append((re.compile(pattern, re.IGNORECASE), f"[가림:{label}]"))

    def add_secret(self, value: str, label: str) -> None:
        """키나 토큰. 뒤가 잘려 온 꼴도 앞의 12글자로 찾는다."""
        self._add(f"{_join(value)}|{_join(value[:12])}{_SECRET_RUN}", label)

    def add_account(self, cano: str, product: str) -> None:
        body = _join(cano, _SEPARATOR)
        tail = f"(?:{_SEPARATOR}{_join(product, _SEPARATOR)})?"
        pattern = body + tail
        if cano.startswith("0"):
            short = cano.lstrip("0")
            pattern += rf"|(?<!\d){short}(?:{product})?(?!\d)"
        self._add(pattern, "계좌번호")

    def add_name(self, name: str) -> None:
        for form in ("NFC", "NFD"):
            chars = "".join(unicodedata.normalize(form, name).split())
            self._add(_join(chars, _SPACE), "이름")

    def scrub(self, text: str) -> str:
        """문자열에서 알고 있는 값을 찾아 바꾼다."""
        for pattern, label in self._rules:
            text = pattern.sub(label, text)
        return text

    def leaks(self, text: str) -> bool:
        """알고 있는 값이 하나라도 있는가 (마지막 관문)."""
        return bool(self.found(text))

    def found(self, text: str) -> list[str]:
        """글에 든 값의 환경 변수의 이름. 토큰은 ``토큰``으로 적는다."""
        labels = [
            label.removeprefix("[가림:").removesuffix("]")
            for pattern, label in self._rules
            if pattern.search(text)
        ]
        return list(dict.fromkeys(SECRET_LABELS.get(x, x) for x in labels))

    def body(self, payload: dict[str, Any], query: Query) -> Any:
        """응답의 본문을 가린다. 계좌 조회는 명세에 있는 칸의 값만 남긴다."""
        fields = RESPONSE_FIELDS[query.name] if query.account else None
        return self._node(payload, fields, hidden=False)

    def params(self, params: Mapping[str, str]) -> Any:
        return self._node(dict(params), None, hidden=False)

    def _node(self, node: Any, fields: frozenset[str] | None, hidden: bool) -> Any:
        if isinstance(node, dict):
            result: dict[str, Any] = {}
            for key, value in node.items():
                name = self._key(key, fields is not None)
                unique, count = name, 2
                while unique in result:
                    unique, count = f"{name}#{count}", count + 1
                result[unique] = self._field(key.lower(), value, fields, hidden)
            return result
        return [
            self._node(item, fields, hidden)
            if isinstance(item, (dict, list))
            else self._leaf(item, hidden or fields is not None)
            for item in node
        ]

    def _key(self, key: str, strict: bool) -> str:
        if strict and not _FIELD_NAME.fullmatch(key):
            return f"[가림:칸의 이름 {len(key)}자]"
        return self.scrub(key)

    def _field(
        self, name: str, value: Any, fields: frozenset[str] | None, hidden: bool
    ) -> Any:
        unknown = fields is not None and name not in fields
        hidden = hidden or unknown or name in ALWAYS_HIDDEN
        if isinstance(value, (dict, list)):
            return self._node(value, fields, hidden)
        misplaced = fields is not None and name in CONTAINER_FIELDS
        return self._leaf(value, hidden or misplaced)

    def _leaf(self, value: Any, hidden: bool) -> Any:
        if not isinstance(value, str) or not value.strip():
            return value
        if hidden:
            kind = "숫자" if isinstance(value, RawNumber) else "문자열"
            return f"[가림:{kind} {len(value)}자]"
        scrubbed = self.scrub(value)
        return value if scrubbed == value else scrubbed


# ── 결과의 자리 ──────────────────────────────────────────────────────────────


def default_out() -> Path:
    return Path.home() / "kis-overseas-probe"


def refuse_repository(out: Path) -> Path:
    """``.git``이 있는 자리나 그 아래면 거부한다."""
    resolved = out.expanduser().resolve()
    if any((parent / ".git").exists() for parent in (resolved, *resolved.parents)):
        raise ProbeError(
            "결과의 자리가 git 저장소 안입니다. --out으로 저장소 밖을 고르세요.", 2
        )
    return resolved


def refuse_secret_place(out: Path, redactor: Redactor) -> None:
    """홈 디렉터리의 앞부분은 빼고, 고른 자리에 가릴 값이 있으면 거부한다."""
    home = Path.home().resolve()
    chosen = out.relative_to(home) if out.is_relative_to(home) else out
    found = redactor.found(str(chosen))
    if found:
        raise ProbeError(
            f"결과의 자리에 환경 변수 {', '.join(found)}의 값이 들어 있습니다. "
            "--out으로 그 값이 없는 자리를 고르세요.",
            2,
        )


class Store:
    """실행 하나의 결과 디렉터리. 관문을 지난 글만 쓴다."""

    def __init__(self, base: Path, env: str, redactor: Redactor) -> None:
        stamp = _utcnow().strftime("%Y%m%dT%H%M%SZ")
        self.directory = base / f"{stamp}-{env}"
        self._redactor = redactor
        self._streams: dict[str, int] = {}
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            self.directory.mkdir(mode=0o700)
        except FileExistsError:
            raise ProbeError("같은 이름의 결과 디렉터리가 이미 있습니다.") from None

    def _checked(self, value: Any, indent: int | None) -> bytes:
        text = to_json(value, indent) + "\n"
        if self._redactor.leaks(text):
            raise ProbeError(
                "가림의 마지막 관문에 걸려 멈춥니다. 이 응답은 쓰지 않았고, "
                "앞서 쓴 결과는 남아 있습니다."
            )
        return text.encode("utf-8")

    def _create(self, filename: str) -> int:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        return os.open(self.directory / filename, flags, 0o600)

    def write(self, name: str, value: Any) -> None:
        """조회 하나의 결과를 JSON 한 파일로 쓴다."""
        data = self._checked(value, indent=2)
        with os.fdopen(self._create(f"{name}.json"), "wb") as handle:
            handle.write(data)

    def append(self, name: str, value: Any) -> None:
        """되풀이의 결과를 받을 때마다 한 줄씩 쓴다."""
        data = self._checked(value, indent=None)
        if name not in self._streams:
            self._streams[name] = self._create(f"{name}.jsonl")
        view = memoryview(data)
        while view:
            view = view[os.write(self._streams[name], view) :]

    def close(self) -> None:
        """열린 파일을 닫고, 쓴 것이 없으면 빈 디렉터리를 지운다."""
        for descriptor in self._streams.values():
            os.close(descriptor)
        self._streams.clear()
        if not any(self.directory.iterdir()):
            self.directory.rmdir()


# ── 전송: 조회 하나와 토큰의 발급 하나 ───────────────────────────────────────


@dataclass
class Credentials:
    app_key: str = field(repr=False)
    app_secret: str = field(repr=False)
    cano: str = field(default="", repr=False)
    product: str = field(default="", repr=False)
    token: str = field(default="", repr=False)


@dataclass
class Reply:
    record: dict[str, Any]
    payload: dict[str, Any] | None = field(default=None, repr=False)
    tr_cont: str = ""

    @property
    def code(self) -> str:
        return response_code(self.payload)


def response_code(payload: dict[str, Any] | None) -> str:
    """영문과 숫자로 된 응답 코드만 돌려준다."""
    for name in ("msg_cd", "error_code"):
        value = (payload or {}).get(name)
        if isinstance(value, str) and _CODE.fullmatch(value):
            return value
    return ""


class Client:
    """호출의 시작 사이를 띄우는 전송. 다시 시도하지 않는다."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        env: str,
        credentials: Credentials,
        redactor: Redactor,
    ) -> None:
        self._session = session
        self._env = env
        self._credentials = credentials
        self._redactor = redactor
        self._last_start: float | None = None

    async def _pace(self) -> None:
        if self._last_start is not None:
            ready = self._last_start + MIN_CALL_GAP_SECONDS
            while (remaining := ready - _monotonic()) > 0:
                await _sleep(remaining)
        self._last_start = _monotonic()

    async def issue_token(self) -> None:
        """토큰을 한 번 발급받아 메모리에만 둔다."""
        await self._pace()
        try:
            async with self._session.post(
                BASE_URLS[self._env] + TOKEN_PATH,
                json={
                    "grant_type": "client_credentials",
                    "appkey": self._credentials.app_key,
                    "appsecret": self._credentials.app_secret,
                },
                allow_redirects=False,
            ) as response:
                status = response.status
                payload = parse_object(await response.read())
        except (aiohttp.ClientError, OSError) as exc:
            raise ProbeError(f"토큰을 받지 못했습니다: {type(exc).__name__}") from None
        code = response_code(payload)
        if code == TOKEN_RATE_LIMITED:
            raise ProbeError(
                f"토큰의 발급 제한({code})입니다. 1분 뒤에 다시 실행하세요."
            )
        token = (payload or {}).get("access_token")
        if status != 200 or not isinstance(token, str) or not _is_secret_shaped(token):
            detail = f"HTTP {status}, 코드 {code or '없음'}"
            raise ProbeError(f"토큰을 받지 못했습니다: {self._redactor.scrub(detail)}")
        self._redactor.add_secret(token, "토큰")
        self._credentials.token = token

    async def fetch(
        self, query: Query, params: Mapping[str, str], next_page: bool = False
    ) -> Reply:
        """표의 행 하나를 조회하고 가린 기록과 받은 본문을 돌려준다."""
        tr_id = query.tr_id(self._env)
        if tr_id is None:
            raise ProbeError("지원하지 않는 조회입니다.")
        headers = {
            "authorization": f"Bearer {self._credentials.token}",
            "appkey": self._credentials.app_key,
            "appsecret": self._credentials.app_secret,
            "tr_id": tr_id,
            "custtype": "P",
        }
        if next_page:
            headers["tr_cont"] = "N"
        record: dict[str, Any] = {
            "request": {
                "name": query.name,
                "method": "GET",
                "path": query.path,
                "tr_id": tr_id,
                "params": self._redactor.params(params),
            }
        }
        await self._pace()
        try:
            async with self._session.get(
                BASE_URLS[self._env] + query.path,
                params=dict(params),
                headers=headers,
                allow_redirects=False,
            ) as response:
                raw = await response.read()
                status = response.status
                received = response.headers
        except (aiohttp.ClientError, OSError) as exc:
            name = self._redactor.scrub(type(exc).__name__)
            record.update(_received_at(_utcnow()), error=name)
            return Reply(record)
        payload = parse_object(raw)
        record.update(_received_at(_utcnow()))
        record["response"] = {
            "status": status,
            "headers": {
                name: self._redactor.scrub(received[name])
                for name in KEPT_HEADERS
                if name in received
            },
            **self._body(query, payload, len(raw)),
        }
        return Reply(record, payload, received.get("tr_cont", "").strip())

    def _body(
        self, query: Query, payload: dict[str, Any] | None, length: int
    ) -> dict[str, Any]:
        if payload is None:
            return {"body_omitted": BODY_OMITTED, "body_bytes": length}
        return {"body": self._redactor.body(payload, query)}


def _received_at(now: datetime) -> dict[str, str]:
    return {
        "received_at_utc": now.isoformat(timespec="milliseconds"),
        "received_at_new_york": now.astimezone(NEW_YORK).isoformat(
            timespec="milliseconds"
        ),
    }


# ── 실행 ─────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Options:
    env: str
    queries: tuple[Query, ...]
    exchange: str
    symbol: str
    watch_minutes: int | None
    interval: int
    out: Path


def blank_records(options: Options) -> list[Any]:
    """받은 값이 없는 기록. 스크립트가 쓰는 고정된 낱말과 날짜만 있다."""
    now = _utcnow()
    end = now + timedelta(minutes=options.watch_minutes or 0)
    midnights = [
        moment.replace(hour=0, minute=0, second=0, microsecond=0)
        for moment in (now, end)
    ]
    dates = [_received_at(moment) for moment in midnights]
    masks = ["문자열 1자", "숫자 1자", "칸의 이름 1자", "토큰", *SECRET_LABELS]
    return [
        dates,
        [f"[가림:{mask}]" for mask in masks],
        [
            {
                "request": {
                    "name": query.name,
                    "method": "GET",
                    "path": query.path,
                    "tr_id": query.tr_id(options.env),
                    "params": dict.fromkeys(query.template(options.env), ""),
                },
                "error": "",
                "response": {
                    "status": 200,
                    "headers": dict.fromkeys(KEPT_HEADERS, ""),
                    "body": dict.fromkeys(RESPONSE_FIELDS.get(query.name, ()), ""),
                    "body_omitted": BODY_OMITTED,
                    "body_bytes": 0,
                },
                "skipped": [SKIP_UNSUPPORTED, SKIP_NO_LAST],
            }
            for query in options.queries
        ],
    ]


def refuse_colliding_values(options: Options, redactor: Redactor) -> None:
    """빈 기록이 마지막 관문에 걸리면 토큰을 받기 전에 끝낸다."""
    found = redactor.found(to_json(blank_records(options), indent=2))
    if found:
        raise ProbeError(
            f"환경 변수 {', '.join(found)}의 값이 기록의 고정된 낱말이나 날짜와 "
            "겹쳐 결과를 쓸 수 없습니다. 아무 요청도 보내지 않았습니다.\n"
            f"{ENV_HOLDER_NAME}라면 성까지 든 이름을 적거나, 비우고 결과를 직접 "
            "훑어보세요.",
            2,
        )


def error_key(reply: Reply) -> str | None:
    """되풀이의 멈춤에서 세는 오류. 잠깐의 오류와 코드 없는 5xx는 세지 않는다."""
    response = reply.record.get("response")
    if response is None:
        return None
    status = response["status"]
    if status == 200 and (reply.payload or {}).get("rt_cd") == "0":
        return None
    if reply.code:
        return None if reply.code in ANTE_TRANSIENT_CODES else reply.code
    return f"HTTP {status}" if 400 <= status < 500 else None


class Runner:
    """고른 조회를 차례로 부르고 결과를 남긴다."""

    def __init__(
        self,
        options: Options,
        credentials: Credentials,
        client: Client,
        store: Store,
        say: Callable[[str], None],
        hide: Callable[[str], str],
    ) -> None:
        self._options = options
        self._hide = hide
        self._client = client
        self._store = store
        self._say = say
        today = _utcnow().astimezone(NEW_YORK).date()
        self._values = {
            "{cano}": credentials.cano,
            "{product}": credentials.product,
            "{exchange}": options.exchange,
            "{account_exchange}": EXCHANGES[options.exchange],
            "{symbol}": options.symbol,
            "{from_date}": (today - timedelta(days=FILLS_DAYS)).strftime("%Y%m%d"),
            "{to_date}": today.strftime("%Y%m%d"),
        }

    def _params(self, query: Query) -> dict[str, str]:
        template = query.template(self._options.env)
        return {key: self._values.get(value, value) for key, value in template.items()}

    def _skip_reason(self, query: Query) -> str | None:
        if query.tr_id(self._options.env) is None:
            return SKIP_UNSUPPORTED
        needs_last = "{last}" in query.template(self._options.env).values()
        if needs_last and "{last}" not in self._values:
            return SKIP_NO_LAST
        return None

    def _report(self, query: Query, reply: Reply) -> None:
        response = reply.record.get("response")
        outcome = f"HTTP {response['status']}" if response else reply.record["error"]
        self._say(f"{query.name}: {outcome} {reply.code}".rstrip())

    def _remember_last(self, query: Query, reply: Reply) -> None:
        output = (reply.payload or {}).get("output")
        last = output.get("last") if isinstance(output, dict) else None
        if query.name != "price" or not isinstance(last, str):
            return
        last = last.strip()
        if _PRICE.fullmatch(last) and last.strip("0."):
            self._values["{last}"] = str(last)

    @staticmethod
    def _stop_if_expired(reply: Reply) -> None:
        if reply.code == TOKEN_EXPIRED:
            raise ProbeError(
                f"토큰이 만료됐습니다({TOKEN_EXPIRED}). 다시 발급하지 않고 멈춥니다."
            )

    async def _pages(self, query: Query) -> list[Reply]:
        params = self._params(query)
        replies = [await self._client.fetch(query, params)]
        while query.paged and len(replies) < MAX_PAGES:
            keys = _next_keys(replies[-1])
            if keys is None:
                break
            params = {**params, **keys}
            replies.append(await self._client.fetch(query, params, next_page=True))
        return replies

    async def once(self) -> None:
        """조회마다 한 번 부르고 JSON 한 파일을 남긴다."""
        for query in self._options.queries:
            reason = self._skip_reason(query)
            if reason is not None:
                self._store.write(query.name, {"name": query.name, "skipped": reason})
                self._say(f"{query.name}: {reason}")
                continue
            replies = await self._pages(query)
            self._store.write(query.name, [reply.record for reply in replies])
            self._report(query, replies[-1])
            self._remember_last(query, replies[-1])
            self._stop_if_expired(replies[-1])

    async def watch(self, minutes: int) -> None:
        """시세 조회를 되풀이하고 받을 때마다 JSONL 한 줄을 남긴다."""
        active: list[Query] = []
        for query in self._options.queries:
            reason = self._skip_reason(query)
            if reason is None:
                active.append(query)
                continue
            self._store.append(query.name, {"name": query.name, "skipped": reason})
            self._say(f"{query.name}: {reason}")
        started = _monotonic()
        deadline = started + minutes * 60
        tick = started
        last_error: str | None = None
        rounds = 0
        while active and tick < deadline:
            while (remaining := tick - _monotonic()) > 0:
                await _sleep(remaining)
            errors: set[str | None] = set()
            for query in active:
                reply = await self._client.fetch(query, self._params(query))
                self._store.append(query.name, reply.record)
                self._report(query, reply)
                self._stop_if_expired(reply)
                errors.add(error_key(reply))
            error = errors.pop() if len(errors) == 1 else None
            rounds = rounds + 1 if error is not None and error == last_error else 1
            last_error = error
            if error is not None and rounds >= MAX_REPEATED_ERROR_ROUNDS:
                raise ProbeError(
                    f"모든 조회가 같은 오류({self._hide(error)})를 {rounds}번 연달아 "
                    "돌려줘 멈춥니다. 토큰이나 키가 거부된 것일 수 있습니다."
                )
            tick += self._options.interval
            while tick < _monotonic():
                tick += self._options.interval


def _next_keys(reply: Reply) -> dict[str, str] | None:
    """이어 받을 쪽이 있으면 받은 키를 그대로 돌려준다."""
    if reply.tr_cont not in ("F", "M") or reply.payload is None:
        return None
    received = {key.lower(): value for key, value in reply.payload.items()}
    keys = {name: received.get(name.lower()) for name in _FIRST_PAGE}
    if not all(isinstance(value, str) for value in keys.values()):
        return None
    if not str(keys["CTX_AREA_NK200"]).strip():
        return None
    return {name: str(value) for name, value in keys.items()}


# ── 명령줄과 환경 변수 ───────────────────────────────────────────────────────


def _is_secret_shaped(value: str) -> bool:
    printable = all("!" <= char <= "~" for char in value)
    return printable and len(value) >= MIN_SECRET_LENGTH


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def read_credentials(needs_account: bool, redactor: Redactor) -> Credentials:
    """환경 변수를 읽고 가림의 목록에 넣는다. 오류에는 변수의 이름만 싣는다."""
    values = {name: _env(name) for name in ENV_VARS}
    for name in (ENV_APP_KEY, ENV_APP_SECRET):
        if not values[name]:
            raise ProbeError(f"환경 변수 {name}가 필요합니다.", 2)
        if not _is_secret_shaped(values[name]):
            raise ProbeError(f"환경 변수 {name}의 꼴이 맞지 않습니다.", 2)
    credentials = Credentials(values[ENV_APP_KEY], values[ENV_APP_SECRET])
    redactor.add_secret(credentials.app_secret, "앱 시크릿")
    redactor.add_secret(credentials.app_key, "앱 키")
    account = values[ENV_ACCOUNT_NO]
    if needs_account and not account:
        raise ProbeError(f"계좌 조회에는 환경 변수 {ENV_ACCOUNT_NO}가 필요합니다.", 2)
    if account:
        match = _ACCOUNT_NO.fullmatch(account)
        if match is None or len(match[1].lstrip("0")) < 6:
            raise ProbeError(f"환경 변수 {ENV_ACCOUNT_NO}의 꼴이 맞지 않습니다.", 2)
        credentials.cano, credentials.product = match[1], match[2]
        redactor.add_account(match[1], match[2])
    name = "".join(values[ENV_HOLDER_NAME].split())
    if name:
        if len(unicodedata.normalize("NFC", name)) < (4 if name.isascii() else 2):
            raise ProbeError(
                f"환경 변수 {ENV_HOLDER_NAME}가 너무 짧습니다. "
                "한글은 두 글자, 영문은 네 글자 이상이어야 합니다.",
                2,
            )
        redactor.add_name(name)
    return credentials


def help_epilog() -> str:
    """조회의 표와 환경 변수의 목록을 코드의 표에서 만든다."""
    lines = [
        "이 저장소의 가상 환경의 파이썬으로 실행한다. 재전송을 끌 수 없는 aiohttp",
        "버전이라는 오류를 만나도 그 가상 환경에서 다시 실행한다.",
        "",
        "부르는 조회 (모두 GET):",
    ]
    for query in QUERIES:
        paper = query.paper_tr_id or "미지원"
        need = "계좌번호 필요" if query.account else "계좌번호를 보내지 않는다"
        lines.append(f"  {query.name}: {query.label}")
        lines.append(f"      {query.path}")
        lines.append(f"      실전 {query.live_tr_id}, 모의투자 {paper}, {need}")
        lines.append(f"      {query.note}")
    lines += ["", "환경 변수 (명령의 인자로는 받지 않는다):"]
    lines += [f"  {name}: {text}" for name, text in ENV_VARS.items()]
    lines += [
        "  값이 셸 기록에 남지 않게 read -rs 이름 으로 받고 export 이름 으로 내보낸다.",
    ]
    lines += [
        "",
        "서버와 함께 쓸 때의 주의:",
        "  실행마다 토큰을 새로 발급받는다. 새 발급이 앞의 토큰을 무효로 만드는지는",
        "  확인하지 못했다. 무효가 되면 같은 앱 키를 쓰는 서버의 호출이 인증 오류로",
        "  실패한다. 그래서 그 앱 키를 쓰는 서버를 멈춘 동안이나 서버가 쓰지 않는",
        "  앱 키로 실행하고, 그것을 밝히는 인자를 붙인다:",
        f"      {CONFIRM_FLAG}",
        "  되풀이하는 동안에도 서버를 켜지 않는다. 그 뒤에 서버의 호출이 인증 오류로",
        "  계속 실패하면 서버를 다시 시작한다.",
        "",
        "되풀이를 멈추는 때:",
        f"  토큰의 만료({TOKEN_EXPIRED})면 바로 멈춘다. 인증의 실패를 뜻하는 다른",
        "  코드는 확인하지 못했다(Ante의 오류 코드의 표에 없다). 그래서 모든 조회가",
        f"  같은 오류를 {MAX_REPEATED_ERROR_ROUNDS}번 연달아 돌려주면 멈춘다.",
        "  Ante가 잠깐의 오류로 보는 코드",
        f"  ({', '.join(sorted(ANTE_TRANSIENT_CODES))})는 세지 않는다.",
        "",
        "물음 1. 프리마켓과 애프터마켓에 현재가와 호가가 갱신되는가 (실전의 키):",
        "  호가는 모의투자에 없고 현재가의 응답에는 시각의 칸이 없어 실전의 키가",
        "  필요하다. 프리마켓의 시작과 정규장의 시작의 앞뒤에 되풀이하고 last, tvol,",
        "  dymd, dhms의 변화를 본다.",
        "      프리마켓의 시작   현지 04:00   한국 18:00 (서머타임 17:00)",
        "      정규장의 시작     현지 09:30   한국 23:30 (서머타임 22:30)",
        "      정규장의 끝       현지 16:00   한국 06:00 (서머타임 05:00)",
        f"  예: --env live --watch-minutes 30 {CONFIRM_FLAG}",
        "물음 2. 증권사의 일봉이 미국 전체 기준과 다른가 (모의투자의 키로 된다):",
        "  daily의 지난 거래일들의 종가와 거래량을 미국 전체 기준의 공개 자료와",
        "  견준다. 당일의 봉은 뺀다(다음 날 정정된다고 명세가 적는다).",
        f"  예: --env paper --query daily {CONFIRM_FLAG}",
        "물음 3. 응답의 실제 모양 (계좌의 조회까지 보려면 실전의 키와 계좌번호):",
        f"  예: --env live {CONFIRM_FLAG}",
        "",
        "결과:",
        "  ~/kis-overseas-probe/ 아래에 실행마다 새 디렉터리(UTC 시각과 환경)를 둔다.",
        "  한 번 실행은 조회마다 JSON 한 파일, 되풀이는 조회마다 JSONL 한 파일이다.",
        "  넘길 것은 그 안의 가린 파일뿐이다. 보유 종목과 금액은 가리지 않으므로",
        "  여전히 개인 자료다. 공개 이슈나 PR에 붙이지 않는다.",
        "",
        "가림의 한계:",
        "  이름의 환경 변수를 주지 않으면, 명세에 있는 칸에 실려 온 이름은 가리지",
        "  못한다. 주더라도 구두점이 낀 이름과 성과 이름의 차례가 바뀐 이름은 찾지",
        "  못한다. 계좌번호와 이름과 키가 base64, 16진수, HTML 엔티티, 전각 숫자로",
        "  바뀌어 오면 찾지 못한다. 결과를 넘기기 전에 사람이 한 번 훑어본다.",
    ]
    return "\n".join(lines)


class QuietParser(argparse.ArgumentParser):
    """오류에 받은 값을 되풀이하지 않는 파서."""

    def error(self, message: str) -> NoReturn:
        """관련된 옵션의 이름만 알린다."""
        options = [
            option
            for action in self._actions
            for option in action.option_strings
            if option.startswith("--") and re.search(rf"{option}(?![\w-])", message)
        ]
        where = f" ({', '.join(options)})" if options else ""
        self.exit(
            2,
            f"인자가 맞지 않습니다{where}. 받은 값은 출력하지 않습니다. "
            "--help를 보세요.\n",
        )


def _symbol(value: str) -> str:
    if not _SYMBOL.fullmatch(value):
        raise ValueError
    return value


def _bounded(low: int, high: int) -> Callable[[str], int]:
    def convert(value: str) -> int:
        number = int(value)
        if not low <= number <= high:
            raise ValueError
        return number

    return convert


def build_parser() -> argparse.ArgumentParser:
    """명령줄 인자의 전부. 경로와 거래 코드와 주소는 받지 않는다."""
    parser = QuietParser(
        description="한국투자증권 해외 주식의 실제 응답을 받아 두는 읽기 전용 조회. "
        "주문과 정정과 취소는 부르지 않는다.",
        epilog=help_epilog(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument(
        "--env",
        choices=("paper", "live"),
        required=True,
        help="모의투자는 paper, 실전은 live. 기본값은 없다",
    )
    parser.add_argument(
        CONFIRM_FLAG,
        dest="confirmed",
        action="store_true",
        help="이 앱 키를 쓰는 서버가 멈췄거나 서버가 쓰지 않는 키임을 밝힌다 (필수)",
    )
    parser.add_argument(
        "--query",
        action="append",
        choices=[query.name for query in QUERIES],
        help="부를 조회. 여러 번 적을 수 있다. 기본은 전부",
    )
    parser.add_argument(
        "--exchange",
        choices=tuple(EXCHANGES),
        default="NAS",
        help="시세의 거래소 코드 (기본 NAS)",
    )
    parser.add_argument(
        "--symbol", type=_symbol, default="AAPL", help="종목 (기본 AAPL)"
    )
    parser.add_argument(
        "--watch-minutes",
        type=_bounded(1, MAX_WATCH_MINUTES),
        help=f"price와 asking만 이 시간(분) 동안 되풀이한다. 최대 {MAX_WATCH_MINUTES}",
    )
    parser.add_argument(
        "--interval",
        type=_bounded(MIN_INTERVAL_SECONDS, 3600),
        default=DEFAULT_INTERVAL_SECONDS,
        help=f"되풀이의 간격(초). 기본 {DEFAULT_INTERVAL_SECONDS}, "
        f"최소 {MIN_INTERVAL_SECONDS}",
    )
    parser.add_argument(
        "--out",
        type=Path,
        help="결과를 둘 자리 (기본 ~/kis-overseas-probe). git 저장소 안은 거부한다",
    )
    return parser


def parse_options(argv: list[str] | None) -> Options:
    """인자를 읽는다. 확인의 인자가 없으면 위험을 알리고 끝낸다."""
    args = build_parser().parse_args(argv)
    if not args.confirmed:
        raise ProbeError(
            "실행하면 토큰을 새로 발급받습니다. 같은 앱 키를 쓰는 서버가 돌고 있으면 "
            "서버의 호출이 인증 오류로 실패할 수 있습니다.\n"
            "그 서버를 멈췄거나 서버가 쓰지 않는 앱 키라면 "
            f"{CONFIRM_FLAG}를 붙여 다시 실행하세요. 아무 요청도 보내지 않았습니다.",
            2,
        )
    watching = args.watch_minutes is not None
    chosen = args.query or (
        WATCHABLE if watching else [query.name for query in QUERIES]
    )
    if watching and not set(chosen) <= set(WATCHABLE):
        raise ProbeError("--watch-minutes는 price와 asking만 되풀이합니다.", 2)
    queries = tuple(query for query in QUERIES if query.name in chosen)
    if all(query.tr_id(args.env) is None for query in queries):
        raise ProbeError("고른 조회를 모두 모의투자가 지원하지 않습니다.", 2)
    return Options(
        env=args.env,
        queries=queries,
        exchange=args.exchange,
        symbol=args.symbol,
        watch_minutes=args.watch_minutes,
        interval=args.interval,
        out=refuse_repository(args.out or default_out()),
    )


async def run(
    options: Options,
    credentials: Credentials,
    redactor: Redactor,
    say: Callable[[str], None],
) -> None:
    """토큰을 한 번 받고 조회를 부른다."""
    timeout = aiohttp.ClientTimeout(total=TIMEOUT_SECONDS)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        if not hasattr(session, "_retry_connection"):
            raise ProbeError(
                "이 aiohttp 버전에서는 끊긴 조회의 재전송을 끌 수 없습니다. "
                "아무 요청도 보내지 않았습니다. 저장소의 가상 환경에서 실행하세요."
            )
        session._retry_connection = False
        store = Store(options.out, options.env, redactor)
        try:
            client = Client(session, options.env, credentials, redactor)
            await client.issue_token()
            say(f"결과의 자리: {store.directory}")
            runner = Runner(options, credentials, client, store, say, redactor.scrub)
            if options.watch_minutes is None:
                await runner.once()
            else:
                await runner.watch(options.watch_minutes)
        finally:
            store.close()
            if store.directory.exists():
                say(f"결과: {store.directory}")
                say(
                    "넘길 것은 이 디렉터리 안의 가린 파일뿐입니다. 보유 종목과 금액이 "
                    "남아 있으니 공개 이슈나 PR에 붙이지 마세요."
                )


def main(argv: list[str] | None = None) -> int:
    """명령의 진입점. 예외는 종류의 이름만 출력한다."""
    redactor = Redactor()

    def say(text: str) -> None:
        print(redactor.scrub(text), flush=True)

    try:
        options = parse_options(argv)
        needs_account = any(
            query.account and query.tr_id(options.env) for query in options.queries
        )
        credentials = read_credentials(needs_account, redactor)
        refuse_secret_place(options.out, redactor)
        refuse_colliding_values(options, redactor)
        say(
            "주의: 토큰을 새로 발급받습니다. 끝날 때까지 이 앱 키를 쓰는 서버를 "
            "켜지 마세요."
        )
        if not _env(ENV_HOLDER_NAME):
            say(
                f"알림: {ENV_HOLDER_NAME}가 비어 있어, 명세에 있는 칸에 이름이 "
                "실려 오면 가리지 못합니다."
            )
        asyncio.run(run(options, credentials, redactor, say))
    except ProbeError as exc:
        print(exc, file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        print("중단했습니다.", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"예상하지 못한 오류: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
