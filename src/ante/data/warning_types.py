"""데이터 저장소와 피드의 파이프라인이 남기는 경고의 종류."""

from __future__ import annotations

from enum import StrEnum


class WarningType(StrEnum):
    """경고 사전의 ``type`` 키에 쓰는 값의 정본.

    리포트는 이 값을 버킷으로 삼아 버킷마다 경고의 상한을 둔다. 그래서 경고의
    종류는 이 enum의 정적인 값만 쓰고, 종목, 날짜, 경로, 메시지 같은 런타임의
    값으로 조립하지 않는다.
    """

    STORE_MERGE = "store_merge"
    """파티션의 merge가 실패해 기존 파일을 보존했다.

    checkpoint의 전진을 막는 게이트다."""
    STORE_RECOVERED = "store_recovered"
    """0바이트 파티션을 새 수집분으로 자동복구했다. checkpoint의 전진을 막지 않는다."""
    INSTRUMENTS_UPDATE = "instruments_update"
    """종목 파일의 갱신이 실패해 건너뛰었다. checkpoint의 전진을 막지 않는다."""
    DERIVED_INDICATORS = "derived_indicators"
    """파생 지표의 계산이 실패했다."""
    EMPTY_CORP_CODE_MAP = "empty_corp_code_map"
    """DART의 corp_code 매핑이 비어 있다."""
    INVALID_SYMBOL = "invalid_symbol"
    """종목 코드의 형식을 위반했다."""
    SCHEMA_VALIDATION = "schema_validation"
    """스키마의 검증을 위반했다."""
    BUSINESS_RULE = "business_rule"
    """비즈니스 규칙을 위반했다."""
    UNTYPED = "untyped"
    """``type`` 키가 없는 경고를 적재할 때의 정규화의 버킷이다. 생산자는 쓰지 않는다."""
