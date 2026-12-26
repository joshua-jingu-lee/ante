import ast
import importlib.util
import io
import re
from pathlib import Path

from ante.config.defaults import DEFAULTS
from ante.eventbus.history import RETAINED_EVENT_TYPES
from ante.treasury.treasury import _SNAPSHOT_RETENTION_DAYS

_SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "generate_db_schema.py"
_SPEC = importlib.util.spec_from_file_location("generate_db_schema", _SCRIPT_PATH)
assert _SPEC is not None
assert _SPEC.loader is not None

generate_db_schema = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(generate_db_schema)


def test_schema_name_pattern_collects_official_schema_constants() -> None:
    assert generate_db_schema._SCHEMA_NAME_RE.match("ORDER_REGISTRY_SCHEMA")
    assert generate_db_schema._SCHEMA_NAME_RE.match("TREASURY_SCHEMA")
    assert generate_db_schema._SCHEMA_NAME_RE.match("_CREATE_TABLE_SQL")


def test_schema_name_pattern_does_not_collect_ddl_suffix() -> None:
    assert generate_db_schema._SCHEMA_NAME_RE.match("ORDER_REGISTRY_DDL") is None
    assert generate_db_schema._SCHEMA_NAME_RE.match("_DDL") is None


def test_ddl_block_keeps_unique_indexes() -> None:
    tables, indexes, all_ddl = generate_db_schema.collect_schemas()
    unique_re = re.compile(r"CREATE\s+UNIQUE\s+INDEX", re.IGNORECASE)
    source_count = len(unique_re.findall(all_ddl))
    assert source_count > 0

    out = io.StringIO()
    generate_db_schema._write_ddl(out, tables, indexes)

    assert len(unique_re.findall(out.getvalue())) == source_count


def test_retention_policies_match_the_code() -> None:
    """지우는 표의 일수는 코드의 값이고, 부르지 않는 정리는 지운다고 적지 않는다."""
    policies = generate_db_schema.RETENTION_POLICIES
    days = DEFAULTS["audit.retention_days"]
    assert policies["audit_log"] == f"{days}일 후 삭제 (`audit.retention_days`)"
    years, rest = divmod(_SNAPSHOT_RETENTION_DAYS, 365)
    assert rest == 0
    assert policies["treasury_daily_snapshots"] == f"{years}년 후 삭제"
    assert policies["dynamic_config_history"] == "영구 보존"
    days = DEFAULTS["db.event_log_retention_days"]
    assert policies["event_log"].startswith(
        f"{days}일 후 삭제 (`db.event_log_retention_days`). "
    )
    kept = re.findall(r"`(\w+Event)`", policies["event_log"])
    assert set(kept) == RETAINED_EVENT_TYPES


def test_unwired_cleanups_have_no_caller() -> None:
    """설정 이력의 정리를 ``src``에서 부르는 자리가 없고, 보존 기간의 정리를 부르는
    자리는 루프 하나다. 바뀌면 보존 정책의 표를 함께 고친다."""
    src = _SCRIPT_PATH.parents[1] / "src" / "ante"
    calls = {
        ast.unparse(node.func)
        for path in src.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in {"cleanup", "cleanup_history"}
    }
    snapshots = {"ports.snapshot.cleanup", "self._snapshot.cleanup"}
    assert calls - snapshots == {"store.cleanup"}


def test_only_the_audit_and_event_logs_are_passed_to_the_cleanup_loop() -> None:
    main = _SCRIPT_PATH.parents[1] / "src" / "ante" / "main.py"
    calls = [
        (ast.unparse(node.func), ast.unparse(node.args[1]))
        for node in ast.walk(ast.parse(main.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and ast.unparse(node.func)
        in {"_start_retention_cleanup", "_retention_cleanup_loop"}
    ]
    assert sorted(calls) == [
        ("_retention_cleanup_loop", "store"),
        ("_start_retention_cleanup", "s.audit_logger"),
        ("_start_retention_cleanup", "s.event_history"),
    ]
