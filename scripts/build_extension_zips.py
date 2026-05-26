#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"


EXTENSIONS = (
    {
        "source": ROOT / "extension",
        "config": "config.js",
        "config_object": "self.EEUM_CONFIG",
        "archive_prefix": "eeum-extension",
    },
    {
        "source": ROOT / "benchmark-extension",
        "config": "config.js",
        "config_object": "self.EEUM_BENCH_CONFIG",
        "archive_prefix": "eeum-benchmark-extension",
    },
)


def manifest_version(extension_dir: Path) -> str:
    manifest = json.loads((extension_dir / "manifest.json").read_text())
    return manifest["version"]


def rewrite_server_url(config_path: Path, config_object: str, server_url: str) -> None:
    text = config_path.read_text()
    marker = f"{config_object} = {{"
    if marker not in text:
        raise RuntimeError(f"{config_path} does not define {config_object}")

    lines = []
    replaced = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("SERVER_URL:"):
            indent = line[: len(line) - len(line.lstrip())]
            lines.append(f'{indent}SERVER_URL: "{server_url}",')
            replaced = True
        else:
            lines.append(line)

    if not replaced:
        raise RuntimeError(f"{config_path} does not define SERVER_URL")

    config_path.write_text("\n".join(lines) + "\n")


def build_zip(source: Path, archive_prefix: str, config_object: str, server_url: str) -> Path:
    version = manifest_version(source)
    archive = DIST / f"{archive_prefix}-v{version}.zip"
    latest_archive = DIST / f"{archive_prefix}-latest.zip"
    release_archive = DIST / f"{archive_prefix}.zip"

    with tempfile.TemporaryDirectory(prefix=f"{archive_prefix}-") as tmp:
        build_dir = Path(tmp) / source.name
        shutil.copytree(
            source,
            build_dir,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"),
        )
        rewrite_server_url(build_dir / "config.js", config_object, server_url)

        if archive.exists():
            archive.unlink()
        subprocess.run(
            ["zip", "-qr", str(archive), "."],
            cwd=build_dir,
            check=True,
        )

    shutil.copy2(archive, latest_archive)
    shutil.copy2(archive, release_archive)
    return archive


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--server-url", required=True)
    args = parser.parse_args()

    DIST.mkdir(exist_ok=True)
    for extension in EXTENSIONS:
        archive = build_zip(
            source=extension["source"],
            archive_prefix=extension["archive_prefix"],
            config_object=extension["config_object"],
            server_url=args.server_url,
        )
        print(archive.relative_to(ROOT))


if __name__ == "__main__":
    main()
