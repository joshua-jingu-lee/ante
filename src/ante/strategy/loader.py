"""StrategyLoader — 전략 파일 동적 로딩."""

from __future__ import annotations

import importlib.machinery
import importlib.util
from pathlib import Path
from types import CodeType

from ante.strategy.base import Strategy
from ante.strategy.exceptions import StrategyLoadError
from ante.strategy.validator import read_strategy_source


class _SourceOnlyLoader(importlib.machinery.SourceFileLoader):
    """바이트코드 캐시를 읽지도 쓰지도 않고 매번 소스를 컴파일하는 로더."""

    def __init__(self, fullname: str, path: str, source: str | None = None) -> None:
        super().__init__(fullname, path)
        self._given_source = source

    def get_code(self, fullname: str) -> CodeType:
        source = self._given_source
        if source is None:
            source = read_strategy_source(Path(self.path))
        return self.source_to_code(source, self.path)


class StrategyLoader:
    """전략 파일을 동적으로 로드하여 Strategy 클래스를 반환."""

    @staticmethod
    def load(filepath: Path, *, source: str | None = None) -> type[Strategy]:
        """전략 파일에서 Strategy 하위 클래스(인스턴스 아님)를 로드.

        ``source`` 를 넘기면 파일을 다시 읽지 않고 그 텍스트를 ``filepath`` 를
        파일 이름으로 컴파일한다. 그 텍스트는 그 경로에서 읽은 것이어야 하고
        로더는 검증하지 않는다. 파일의 존재 검사는 그대로 한다.

        Raises:
            StrategyLoadError: 파일 로드 실패 또는 Strategy 하위 클래스 미발견
        """
        if not filepath.exists():
            raise StrategyLoadError(f"File not found: {filepath}")

        name = f"strategy_{filepath.stem}"
        spec = importlib.util.spec_from_file_location(name, filepath)
        if spec is None or spec.loader is None:
            raise StrategyLoadError(f"Cannot load module: {filepath}")
        spec.loader = _SourceOnlyLoader(name, str(filepath), source)

        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except Exception as e:
            raise StrategyLoadError(f"Failed to execute module {filepath}: {e}") from e

        strategy_classes = [
            obj
            for obj in vars(module).values()
            if isinstance(obj, type)
            and issubclass(obj, Strategy)
            and obj is not Strategy
            and obj.__module__ == module.__name__
        ]

        if len(strategy_classes) == 0:
            raise StrategyLoadError(f"No Strategy subclass found in {filepath}")
        if len(strategy_classes) > 1:
            raise StrategyLoadError(
                f"Multiple Strategy subclasses in {filepath}: "
                f"{[c.__name__ for c in strategy_classes]}"
            )

        return strategy_classes[0]
