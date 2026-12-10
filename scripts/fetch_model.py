"""Download the NER model into backend/models/citation-ner-int8 (development).

Release builds don't bundle the model: the installer or the app downloads
it once per machine. For a source checkout run:

    uv run python scripts/fetch_model.py

Files are SHA-256 verified against atfi_app/model_manifest.json.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from atfi_app import net  # noqa: E402
from atfi_app.model_manager import EXCLUSION_MANIFEST_PATH, MANIFEST_PATH, load_manifest  # noqa: E402


def _fetch_one(manifest_path: Path, target: Path) -> bool:
    manifest = load_manifest(manifest_path)
    for f in manifest["files"]:
        dest = target / f["name"]
        if (
            dest.exists()
            and dest.stat().st_size == f["size"]
            and net.sha256_file(dest).lower() == f["sha256"].lower()
        ):
            print(f"up to date  {manifest['name']}/{f['name']}")
            continue
        for url in f["urls"]:
            schemes = ("https",) if url.lower().startswith("https://") else ("https", "http")
            try:
                print(f"downloading {manifest['name']}/{f['name']} from {url}")
                net.download_file(
                    url,
                    dest,
                    expected_sha256=f["sha256"],
                    expected_size=f["size"],
                    allowed_schemes=schemes,
                )
                break
            except Exception as exc:  # noqa: BLE001
                print(f"  failed: {exc}")
                dest.with_name(dest.name + ".part").unlink(missing_ok=True)
        else:
            print(f"could not download {manifest['name']}/{f['name']}", file=sys.stderr)
            return False
    print(f"Model ready in {target}")
    return True


def main() -> int:
    ok_ner = _fetch_one(MANIFEST_PATH, ROOT / "backend" / "models" / "citation-ner-int8")
    ok_excl = _fetch_one(EXCLUSION_MANIFEST_PATH, ROOT / "backend" / "models" / "citation-exclusion-int8")
    return 0 if (ok_ner and ok_excl) else 1


if __name__ == "__main__":
    sys.exit(main())
