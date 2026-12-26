import json

import pytest

from dedupelens.samples import SampleDataError, create_sample_data
from dedupelens.scanner import scan_folder
from dedupelens.service import Service


def test_scanner_finds_exactly_the_duplicates_the_generator_planted(tmp_path):
    output = tmp_path / "sample"
    create_sample_data(output)
    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))

    result = scan_folder(output / "files")

    found = sorted(
        sorted(file.path.relative_to(result.root).as_posix() for file in group.files)
        for group in result.duplicate_groups
    )
    assert len(found) == 3
    assert found == sorted(sorted(group) for group in manifest["exact_duplicate_groups"])


def test_refuses_to_touch_a_folder_it_did_not_create(tmp_path):
    (tmp_path / "files").mkdir()
    precious = tmp_path / "files" / "precious.txt"
    precious.write_text("keep me", encoding="utf-8")

    with pytest.raises(SampleDataError):
        create_sample_data(tmp_path, reset=True)

    assert precious.read_text(encoding="utf-8") == "keep me"


def test_reset_restores_generated_files(tmp_path):
    output = tmp_path / "sample"
    create_sample_data(output)
    report = output / "files" / "documents" / "report.txt"
    original = report.read_bytes()
    report.write_bytes(b"changed")

    with pytest.raises(SampleDataError):
        create_sample_data(output)
    create_sample_data(output, reset=True)

    assert report.read_bytes() == original


def test_generator_plants_near_duplicates_that_are_found(tmp_path, data_dir):
    output = tmp_path / "sample"
    create_sample_data(output)
    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))

    with Service(data_dir) as service:
        scan_id, scan = service.scan(output / "files")
        result = service.find_similar(scan_id)

    found = {
        tuple(ref.removeprefix(str(scan.root)).replace("\\", "/")[1:] for ref in refs)
        for refs in ((pair.left, pair.right) for pair in result.pairs)
    }
    assert len(manifest["near_duplicates"]) == 9
    assert found == {tuple(pair) for pair in manifest["near_duplicates"]}
