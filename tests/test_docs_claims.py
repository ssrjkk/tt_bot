"""Документация обещает то, что репозиторий может подтвердить.

Сюда попадают два класса заявлений. Первый — бинарные витрины (PNG/JPEG): их пиксели
гейт не читает, поэтому `docs/proof-manifest.json` хранит git-blob хэш HTML, из которого
файл был отрендерен, и геометрию съёмки; тест сверяет и хэш источника, и реальные
размеры картинки. Второй — числа на страницах: порог покрытия на витрине обязан
совпадать с тем, что реально требует CI, иначе лендинг врёт про чужой прогон.
"""

import hashlib
import json
import re
import struct
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "docs" / "proof-manifest.json"
IMAGE_SUFFIXES = (".png", ".jpg")


def _manifest():
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert data["comment"], "манифест без объяснения — его правят первым делом"
    assert data["assets"], "манифест пуст — гейт ничего не проверяет"
    return data


def _blob(path: Path) -> str:
    data = path.read_bytes()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _pixel_dims(path: Path):
    """Размеры картинки из её же заголовка: PNG IHDR и JPEG SOF-сегмент."""
    data = path.read_bytes()
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        assert data[12:16] == b"IHDR", path
        return struct.unpack(">II", data[16:24])
    assert data[:2] == b"\xff\xd8", path
    i = 2
    while i < len(data) - 9:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xC0, 0xC1, 0xC2, 0xC3):
            start = i + 5
            end = i + 9
            high, wide = struct.unpack(">HH", data[start:end])
            return wide, high
        if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        head = i + 2
        tail = i + 4
        i += 2 + struct.unpack(">H", data[head:tail])[0]
    raise AssertionError(f"в {path.name} нет SOF-сегмента")


def _assets():
    return _manifest()["assets"]


def test_binary_proof_assets_match_their_text_sources():
    for asset in _assets():
        source = ROOT / asset["source"]
        target = ROOT / asset["file"]
        assert target.is_file(), asset["file"]
        assert _blob(source) == asset["source_blob"], (
            f"{asset['file']} отрендерен из другой версии {asset['source']}: "
            "перерендери и обнови хэш"
        )


def test_manifest_covers_every_binary_asset_under_docs():
    on_disk = {
        str(path.relative_to(ROOT)).replace("\\", "/")
        for path in (ROOT / "docs").rglob("*")
        if path.is_file() and path.suffix in IMAGE_SUFFIXES
    }
    declared = {asset["file"] for asset in _assets()}
    assert declared == on_disk, {
        "в манифесте нет": sorted(on_disk - declared),
        "на диске нет": sorted(declared - on_disk),
    }


def test_declared_capture_geometry_matches_the_pixels():
    """Поле render — не проза: viewport и scale обязаны совпадать с реальными пикселями."""
    for asset in _assets():
        render = asset["render"]
        assert render.startswith("headless chromium via CDP"), render
        viewport = re.search(r"viewport (\d+)x(\d+)", render)
        scale = re.search(r"scale (\d+)", render)
        assert viewport and scale, render
        fmt = re.search(r"(png|jpeg quality \d+)", render)
        assert fmt, render
        wide, high = _pixel_dims(ROOT / asset["file"])
        factor = int(scale.group(1))
        assert (wide, high) == (
            int(viewport.group(1)) * factor,
            int(viewport.group(2)) * factor,
        ), (asset["file"], (wide, high), render)


def test_showcase_coverage_claim_is_the_threshold_ci_enforces():
    """Витрина не вправе хвастаться покрытием, которого рабочий прогон не требует."""
    thresholds = {}
    for rel in (".github/workflows/ci.yml", "Makefile"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        found = set(re.findall(r"--cov-fail-under=(\d+)", text))
        assert len(found) == 1, (rel, found)
        thresholds[rel] = int(found.pop())
    assert len(set(thresholds.values())) == 1, thresholds
    enforced = thresholds[".github/workflows/ci.yml"]

    landing = (ROOT / "docs" / "showcase" / "index.html").read_text(encoding="utf-8")
    claims = set(re.findall(r"CI ≥ (\d+)% покрытия", landing))
    assert claims == {str(enforced)}, claims
