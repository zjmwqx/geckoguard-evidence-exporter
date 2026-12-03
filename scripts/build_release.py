"""Build the v1.0.0 offline distribution from its public file allowlist."""
import os
from pathlib import Path
import stat
import tempfile
from zipfile import ZIP_STORED, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "dist" / "geckoguard-evidence-exporter-v1.0.0.zip"
FILES = (
    "export_preswap.py",
    "test_export.py",
    "README.md",
    "LICENSE",
    "COMMERCIAL_CHECKLIST.md",
    "examples/synthetic-preswap.json",
    "examples/synthetic-improved-quote.json",
    "examples/synthetic-allow-p02-shape.json",
    "examples/synthetic-preswap.csv",
    "examples/synthetic-batch.csv",
)


def build():
    ARCHIVE.parent.mkdir(exist_ok=True)
    staged = None
    try:
        with tempfile.NamedTemporaryFile(dir=ARCHIVE.parent, prefix=".release-", suffix=".tmp", delete=False) as stream:
            staged = Path(stream.name)
            with ZipFile(stream, "w", compression=ZIP_STORED) as archive:
                for name in FILES:
                    entry = ZipInfo(name, date_time=(2026, 12, 3, 0, 0, 0))
                    entry.create_system = 3
                    entry.external_attr = (stat.S_IFREG | 0o644) << 16
                    archive.writestr(entry, (ROOT / name).read_bytes())
        with ZipFile(staged) as archive:
            bad_member = archive.testzip()
            if bad_member is not None:
                raise ValueError(f"ZIP verification failed for {bad_member}")
        os.replace(staged, ARCHIVE)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)
    return ARCHIVE


if __name__ == "__main__":
    print(build())
