"""Issue #61: Polars stays optional. These tests run without the polars
extra: Akad never imports polars unless a Polars object is passed."""
from __future__ import annotations

import subprocess
import sys
import textwrap

from akad import polars_input

_RUN = textwrap.dedent("""
    import sys
    {block}
    import pandas as pd
    import pyarrow as pa
    import akad
    from akad.models.contract import DataContract

    contract = DataContract.model_validate({{
        "apiVersion": "datacontract/v1", "kind": "DataContract",
        "metadata": {{"name": "t", "version": "1.0.0", "owner": {{"team": "t", "email": "t@example.com"}}}},
        "dataset": {{"format": "parquet", "location": "/tmp/x.parquet"}},
        "quality": [{{"column": "x", "min_value": 0}}],
    }})
    for frame in (pd.DataFrame({{"x": [1, -1]}}), pa.table({{"x": [1, -1]}})):
        assert akad.validate_dataframe(frame, contract).overall_status.value == "BREACH"
    try:
        akad.validate_dataframe(object(), contract)
    except TypeError as exc:
        assert "polars DataFrame or LazyFrame" in str(exc), exc
    else:
        raise AssertionError("no TypeError")
    print("polars" in sys.modules and sys.modules["polars"] is not None)
""")


def _run(block: str) -> str:
    done = subprocess.run(  # noqa: S603 - this interpreter, a fixed script
        [sys.executable, "-c", _RUN.format(block=block)], capture_output=True, text=True, check=False, timeout=120,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_validation_works_when_polars_cannot_be_imported() -> None:
    # sys.modules["polars"] = None makes every `import polars` fail, as if
    # the extra were not installed.
    assert _run('sys.modules["polars"] = None') == "False"


def test_pandas_and_arrow_input_never_import_polars() -> None:
    assert _run("") == "False"


class _Fake:
    pass


def test_polars_objects_are_recognised_by_module_name() -> None:
    frame_cls = type("DataFrame", (), {"__module__": "polars.dataframe.frame"})
    lazy_cls = type("LazyFrame", (), {"__module__": "polars.lazyframe.frame"})
    subclass = type("MyFrame", (frame_cls,), {"__module__": "mypkg"})
    assert polars_input.is_polars(frame_cls())
    assert polars_input.is_polars(lazy_cls())
    assert polars_input.is_polars(subclass())
    assert polars_input._polars_class(subclass()) == "DataFrame"
    look_alike = type("DataFrame", (), {"__module__": "polars_extra.frame"})
    assert not polars_input.is_polars(look_alike())
    assert not polars_input.is_polars(_Fake())
