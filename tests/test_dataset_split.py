from pathlib import Path

import pytest

from common.dataset_split import ohio_csv_filename, ohio_csv_path, ohio_csv_paths


def test_ohio_csv_path_supports_supported_layouts(tmp_path: Path):
    patient = "591"
    split = "testing"
    filename = ohio_csv_filename(patient, split)

    nested = tmp_path / "591"
    nested.mkdir()
    nested_csv = nested / filename
    nested_csv.write_text("G(t)\n6.0\n", encoding="utf-8")
    assert ohio_csv_path(tmp_path, patient, split) == nested_csv

    glucose_classification = tmp_path / "GlucoseClassification" / "540"
    glucose_classification.mkdir(parents=True)
    classification_csv = glucose_classification / ohio_csv_filename("540", split)
    classification_csv.write_text("G(t)\n6.0\n", encoding="utf-8")
    assert ohio_csv_path(tmp_path, "540", split) == classification_csv


def test_ohio_csv_path_rejects_missing_file(tmp_path: Path):
    with pytest.raises(FileNotFoundError, match="OhioT1DM CSV"):
        ohio_csv_path(tmp_path, "591", "testing")


def test_ohio_csv_paths_finds_only_requested_split(tmp_path: Path):
    (tmp_path / "591").mkdir()
    testing = tmp_path / "591" / ohio_csv_filename("591", "testing")
    training = tmp_path / "591" / ohio_csv_filename("591", "training")
    testing.write_text("G(t)\n6.0\n", encoding="utf-8")
    training.write_text("G(t)\n6.0\n", encoding="utf-8")

    assert ohio_csv_paths(tmp_path, "testing") == [testing]
