"""The generated fixture files match the read state declared in the manifest."""

from pathlib import Path

import pytest
import yaml
from PIL import Image

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


@pytest.fixture(scope="module")
def manifest():
    with open(FIXTURES / "manifest.yaml", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def _docs(manifest):
    for fx in manifest["fixtures"]:
        for doc in fx["documents"]:
            yield FIXTURES / fx["id"] / doc["file"], doc


def test_every_manifest_document_exists(manifest):
    missing = [str(p) for p, _ in _docs(manifest) if not p.is_file()]
    assert not missing, f"run tools/generate_fixtures.py; missing: {missing}"


def test_every_fixture_folder_holds_only_manifest_documents(manifest):
    for fx in manifest["fixtures"]:
        on_disk = {p.name for p in (FIXTURES / fx["id"]).iterdir()}
        assert on_disk == {d["file"] for d in fx["documents"]}, fx["id"]


def test_files_match_their_declared_read_state(manifest):
    for path, doc in _docs(manifest):
        state = doc["read_state"]
        if state == "zero_byte":
            assert path.stat().st_size == 0, path
        elif state == "corrupt":
            assert path.stat().st_size > 0, path
            with pytest.raises(Exception):
                with Image.open(path) as im:
                    im.load()
        else:  # readable and illegible both open as images
            with Image.open(path) as im:
                im.load()
                assert im.format == "PNG", path
