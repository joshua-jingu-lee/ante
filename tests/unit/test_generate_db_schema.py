import importlib.util
import io
import re
from pathlib import Path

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
