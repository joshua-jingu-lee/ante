"""Strategy 모듈 예외."""


class StrategyError(Exception):
    """Strategy 기본 예외."""

    pass


class StrategyNotFoundError(StrategyError):
    """전략을 찾을 수 없음.

    클래스 레벨 ``code`` 속성은 IPC 서버가
    ``ipc_error_payload``로 안정 코드
    ``"STRATEGY_NOT_FOUND"`` 를 노출하도록 한다. ``StrategyRegistry.update_status``
    가 missing strategy 에 대해 raise 하면 CLI ``strategy set-status`` 가
    typed code envelope 으로 종료한다.
    """

    code: str = "STRATEGY_NOT_FOUND"


class StrategyLoadError(StrategyError):
    """전략 파일 로드 실패.

    클래스 레벨 ``code`` 는 IPC 서버와 CLI 진입점 훅이 쓰는 registry-first
    lookup(``error_spec_for_exception``) 이 동일 ``STRATEGY_LOAD_ERROR``
    안정 코드를 surface 하도록 정렬한다. CLI ``strategy submit`` 의 load 단계
    에러 봉투(``details.stage="load"`` / ``code="STRATEGY_LOAD_ERROR"``)와 동일 SSOT.
    """

    code: str = "STRATEGY_LOAD_ERROR"


class StrategyValidationError(StrategyError):
    """전략 검증 실패.

    클래스 레벨 ``code`` 는 CLI ``strategy submit`` /
    ``strategy list --status`` 의 ``STRATEGY_VALIDATION_ERROR`` surface 와
    동일 안정 코드 SSOT. 진입점 훅의 레지스트리 조회
    (``error_spec_for_exception``)가 본 typed 코드를 envelope 에 노출한다.
    """

    code: str = "STRATEGY_VALIDATION_ERROR"


class StrategyFileAccessError(StrategyError):
    """전략 파일 접근 오류.

    클래스 레벨 ``code`` 는 파일 시스템 접근 실패의 안정 코드 surface 다.
    taxonomy 카테고리는 ``external`` (파일 시스템은 외부 의존성).
    """

    code: str = "STRATEGY_FILE_ACCESS_ERROR"


class IncompatibleExchangeError(StrategyError):
    """전략의 exchange와 계좌의 exchange가 호환되지 않음.

    클래스 레벨 ``code`` 는 전략 ↔ 계좌 호환성 검증 거부의 안정 코드 다.
    taxonomy 카테고리는 ``validation`` (호환성 invariant 위반).
    """

    code: str = "STRATEGY_INCOMPATIBLE_EXCHANGE"


class StrategyAdoptionRequiresApprovalError(StrategyError, ValueError):
    """채택으로의 상태 변경 거부 — 채택은 ``strategy_adopt`` 결재로만 한다.

    상태 변경 경로(CLI·IPC ``strategy set-status``)가 받는 상태 전이 오류와 같은
    안정 코드 ``STRATEGY_INVALID_STATUS_TRANSITION`` 으로 나간다.
    """

    code: str = "STRATEGY_INVALID_STATUS_TRANSITION"


class StrategyStatusTransitionError(StrategyError, ValueError):
    """전이표가 허용하지 않는 상태 전이 — 상태 변경과 결재 실행 모두 같은 예외다.

    서버가 꺼진 ``strategy set-status`` 가 내는 코드와 같은 안정 코드
    ``STRATEGY_INVALID_STATUS_TRANSITION`` 으로 IPC 에서도 나간다.
    """

    code: str = "STRATEGY_INVALID_STATUS_TRANSITION"


class StrategyNotAdoptedError(StrategyError):
    """봇에 새로 묶을 수 없는 전략 — 실전 계좌의 미채택 또는 폐기.

    클래스 레벨 ``code`` 는 봇 생성·전략 변경 거부의 안정 코드다. taxonomy
    카테고리는 ``state_conflict`` (전략의 상태가 배정을 허용하지 않음).
    """

    code: str = "STRATEGY_NOT_ADOPTED"
