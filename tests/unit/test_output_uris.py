"""Reports, results and failed rows written to a URI (wishlist F3).

``s3://bucket/x`` used to become a local directory named ``s3:``. ``file://``
goes through the same pyarrow filesystem code as ``s3://``; the S3 run itself
is in tests/integration/test_s3_real.py.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pyarrow.fs as pafs
import pyarrow.parquet as pq
import pytest
from typer.testing import CliRunner

from akad import DataContractValidator
from akad.cli import app


@pytest.fixture
def contract(tmp_path, monkeypatch) -> Path:
    pd.DataFrame({"id": [1, -2]}).to_parquet(tmp_path / "a.parquet", index=False)
    path = tmp_path / "c.yaml"
    path.write_text(
        "apiVersion: datacontract/v1\nkind: DataContract\n"
        "metadata: {name: t, version: 1.0.0, owner: {team: a, email: a@example.com}}\n"
        f"dataset: {{format: parquet, location: '{(tmp_path / 'a.parquet').as_posix()}'}}\n"
        "on_breach: warn\nquality: [{column: id, min_value: 0}]\n", encoding="utf-8",
    )
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    return path


def _validate(contract, *options):
    return CliRunner().invoke(app, ["validate", "-c", str(contract), *options])


def test_results_dir_and_report_go_to_the_uri(contract, tmp_path):
    out = tmp_path / "out"
    run = _validate(contract, "--results-dir", out.as_uri(), "--report", (tmp_path / "r.html").as_uri())
    assert run.exit_code == 1, run.output
    (result,) = out.glob("*[0-9a-f].json")
    assert json.loads(result.read_text(encoding="utf-8"))["overall_status"] == "BREACH"
    assert (out / "junit.xml").is_file()
    assert "<html" in (tmp_path / "r.html").read_text(encoding="utf-8")
    assert f"Wrote {out.as_uri()}/{result.name}" in run.output.replace("\n", "")


def test_failed_rows_go_to_the_uri(contract, tmp_path):
    out = tmp_path / "failed"
    run = _validate(contract, "--failed-rows", out.as_uri())
    (manifest,) = out.glob("*/manifest.json")
    (entry,) = json.loads(manifest.read_text(encoding="utf-8"))["files"]
    assert pq.read_table(manifest.parent / entry["file"]).column("id").to_pylist() == [-2]
    assert "manifest.json" in run.output


def test_failed_rows_uri_from_python(contract, tmp_path):
    DataContractValidator(contract_path=contract, failed_rows_dir=(tmp_path / "f").as_uri()).validate()
    assert list((tmp_path / "f").glob("*/manifest.json"))


@pytest.mark.parametrize("option", ["--results-dir", "--failed-rows", "--report"])
def test_an_unknown_scheme_is_refused_before_the_run(contract, option):
    run = _validate(contract, option, "ftp://host/x.html")
    assert run.exit_code == 2
    assert "ftp" in run.output
    assert "COMPLIANT" not in run.output and "BREACH" not in run.output
    assert list(Path.cwd().iterdir()) == []


def test_an_unwritable_uri_exits_2_and_leaves_nothing_behind(contract, tmp_path):
    (tmp_path / "file").write_text("x", encoding="utf-8")
    run = _validate(contract, "--results-dir", (tmp_path / "file").as_uri())
    assert run.exit_code == 2
    assert "cannot write" in run.output
    assert list(Path.cwd().iterdir()) == []


def test_credentials_in_a_uri_are_not_printed():
    from akad.outputs import shown

    assert "secret" not in shown("s3://key:secret@bucket/x")


def test_local_paths_stay_local(contract):
    run = _validate(contract, "--results-dir", "out")
    assert run.exit_code == 1
    assert (Path.cwd() / "out" / "junit.xml").is_file()


def test_write_only_access_is_enough(contract, tmp_path, monkeypatch):
    """A bucket policy may allow writing and not reading back."""
    class WriteOnly:
        type_name = "s3"

        def open_output_stream(self, path):
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            return pafs.LocalFileSystem().open_output_stream(path)

        def get_file_info(self, _path):
            raise OSError("ACCESS_DENIED during HeadObject")

    fake = SimpleNamespace(from_uri=lambda uri: (WriteOnly(), f"{tmp_path.as_posix()}/{uri.partition('://')[2]}"))
    monkeypatch.setattr("akad.outputs.pafs", SimpleNamespace(FileSystem=fake, FileType=pafs.FileType))
    run = _validate(contract, "--failed-rows", "s3://bucket/failed")
    assert run.exit_code == 1, run.output
    assert len(list((tmp_path / "bucket" / "failed").glob("*/manifest.json"))) == 1
    assert "Wrote s3://bucket/failed/" in run.output


def test_no_manifest_is_named_when_the_dataset_could_not_be_read(contract, tmp_path):
    (tmp_path / "a.parquet").unlink()
    run = _validate(contract, "--failed-rows", (tmp_path / "failed").as_uri())
    assert run.exit_code == 2
    assert "manifest.json" not in run.output
