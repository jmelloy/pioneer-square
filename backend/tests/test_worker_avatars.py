"""The backend's curated avatars must match the deployed portrait assets."""

import json
import re
from pathlib import Path


def test_worker_avatar_catalog_matches_deployed_portraits():
    backend = Path(__file__).resolve().parents[1]
    catalog = json.loads((backend / "worker_avatars.json").read_text())
    portraits = backend.parent / "frontend/public/avatars/workers"
    assert json.loads((portraits / "manifest.json").read_text()) == catalog
    ids = [avatar["id"] for avatar in catalog]
    assert len(ids) == len(set(ids)) == 21
    assert set(ids) == {path.stem for path in portraits.glob("*.webp")}
    for avatar in catalog:
        assert re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", avatar["id"])
        assert 0 < len(avatar["description"].strip()) <= 300
        header = (portraits / f"{avatar['id']}.webp").read_bytes()[:30]
        assert header[:4] == b"RIFF" and header[8:12] == b"WEBP"
        assert header[12:16] == b"VP8X"
        width = int.from_bytes(header[24:27], "little") + 1
        height = int.from_bytes(header[27:30], "little") + 1
        side = avatar["crop"][2]
        assert side > 0
        assert (width, height) == (side, side)
