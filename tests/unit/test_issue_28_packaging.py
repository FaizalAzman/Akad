"""Tests for Issue #28: packaging, Python 3.11 floor, py.typed, __all__, and CI matrix."""
from __future__ import annotations

import tomllib
from pathlib import Path

import akad


class TestPackagingAndPublicAPI:
    def test_py_typed_marker_exists(self):
        assert (Path(akad.__file__).parent / "py.typed").is_file()

    def test_public_all_exports_documented_apis(self):
        expected = {
            "DataContractValidator",
            "DataContractError",
            "DataContractBreachError",
            "DataContractEvaluationError",
            "DataContract",
            "ValidationResult",
            "ClauseResult",
            "ClauseStatus",
            "OverallStatus",
            "load_contract",
            "validate",
            "validate_dataframe",
            "diff_contracts",
            "DiffEntry",
            "DiffSeverity",
            "register_reader",
            "unregister_reader",
            "get_reader",
            "registered_formats",
            "DataReader",
            "DataReadError",
            "__version__",
        }
        assert expected.issubset(set(akad.__all__))
        for name in expected:
            assert hasattr(akad, name)

    def test_pyproject_requires_python_311_and_bounds_core_deps(self):
        data = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
        assert data["project"]["requires-python"] == ">=3.11"
        for dep in data["project"]["dependencies"]:
            assert "<" in dep, f"Core dependency missing upper bound: {dep}"

    def test_ci_has_matrix_and_coverage_threshold(self):
        ci = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
        assert "windows-latest" in ci
        assert '"3.11"' in ci
        assert "--cov-fail-under=85" in ci
