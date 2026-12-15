import hashlib
import io
import json
import sys
import tarfile
import urllib.request
from pathlib import Path

import pytest

from kiro_headless_service.infrastructure import installer
from kiro_headless_service.infrastructure.release import CLI_VERSION, RELEASE


@pytest.fixture
def release(tmp_path):
    archive = tmp_path / "release.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        for name in ("kiro-cli",):
            data = ("test executable " + name).encode()
            member = tarfile.TarInfo("kirocli/bin/" + name)
            member.size = len(data)
            bundle.addfile(member, io.BytesIO(data))
    raw = archive.read_bytes()
    package = {
        "targetTriple": "aarch64-unknown-linux-gnu",
        "fileType": "tarGz",
        "variant": "headless",
        "download": "99.1.0/kirocli-aarch64-linux.tar.gz",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "size": len(raw),
    }
    index = {
        "versions": [
            {
                "version": "99.1.0",
                "packages": [
                    {**package, "fileType": "zip"},
                    package,
                ],
            }
        ]
    }
    return archive, package, index


def test_installer_uses_ci_manifest_and_ignores_runtime_version(release, tmp_path, monkeypatch):
    archive, package, index = release
    calls = []

    def urlopen(url, **kwargs):
        calls.append(url)
        return io.BytesIO(
            json.dumps(index).encode() if url == installer.INDEX_URL else archive.read_bytes()
        )

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    output = tmp_path / "install"
    manifest = tmp_path / "release.json"
    manifest.write_text(
        json.dumps(
            {
                "version": "99.1.0",
                "engine": "v3",
                "binaries": ["kiro-cli"],
                "packages": {
                    "arm64": {
                        **package,
                        "url": "https://mirror.example.com/release.tar.gz",
                    }
                },
            }
        )
    )
    args = [
        "fetch_kiro.py",
        "--arch",
        "arm64",
        "--output",
        str(output),
        "--manifest",
        str(manifest),
    ]
    monkeypatch.setenv("KHS_CLI_VERSION", "2.26.1")
    monkeypatch.setattr(sys, "argv", args)
    installer.main()
    provenance = json.loads((output / "provenance.json").read_text())
    assert provenance["version"] == "99.1.0"
    assert provenance["engine"] == "v3"
    assert provenance["architecture"] == "arm64"
    assert provenance["sha256"] == package["sha256"]
    assert calls == ["https://mirror.example.com/release.tar.gz"]
    assert sorted(p.name for p in (output / "bin").iterdir()) == ["kiro-cli"]
    assert set(provenance["binaries"]) == {"kiro-cli"}


def test_external_manifest_and_archive_work_offline(release, tmp_path, monkeypatch):
    archive, package, _ = release

    def no_network(*args, **kwargs):
        pytest.fail("offline install attempted a network request")

    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "version": "99.1.0",
                "packages": {
                    "arm64": {
                        "url": "https://mirror.example.com/kiro.tar.gz",
                        **package,
                    }
                },
            }
        )
    )
    output = tmp_path / "install"
    installer.fetch("99.1.0", "arm64", output, archive, manifest)
    assert json.loads((output / "provenance.json").read_text())["version"] == "99.1.0"
    with pytest.raises(ValueError, match="manifest version"):
        installer.resolve_package("99.2.0", "arm64", manifest)


@pytest.mark.parametrize("version,arch", [("99.2.0", "arm64"), ("99.1.0", "amd64")])
def test_unavailable_release_or_architecture_fails(release, monkeypatch, version, arch):
    _, _, index = release
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *a, **k: io.BytesIO(json.dumps(index).encode())
    )
    with pytest.raises(ValueError, match="release " + version):
        installer.resolve_package(version, arch)


def test_checksum_failure_preserves_previous_install(release, tmp_path):
    archive, package, _ = release
    output = tmp_path / "install"
    (output / "bin").mkdir(parents=True)
    old = output / "bin/kiro-cli"
    old.write_text("previous executable")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "version": "99.1.0",
                "binaries": ["kiro-cli"],
                "packages": {
                    "arm64": {
                        **package,
                        "url": "https://mirror.example.com/release.tar.gz",
                        "sha256": "0" * 64,
                    }
                },
            }
        )
    )
    with pytest.raises(ValueError, match="integrity check failed"):
        installer.fetch("99.1.0", "arm64", output, archive, manifest)
    assert old.read_text() == "previous executable"
    assert not (output / "provenance.json").exists()


def test_pinned_standalone_release_manifest():
    package = installer.resolve_package(
        CLI_VERSION, "amd64", Path("src/kiro_headless_service/kiro-release.json")
    )
    assert CLI_VERSION == "3.10.3" and installer.required_binaries(RELEASE) == ("kiro-cli",)
    assert package["url"].endswith(f"/{CLI_VERSION}/kirocli-x86_64-linux.tar.gz")


def test_legacy_layout_without_an_explicit_manifest_field():
    assert installer.required_binaries({"version": "2.37.1"}) == (
        "kiro-cli",
        "kiro-cli-chat",
        "kiro-cli-term",
    )
    assert installer.required_binaries({"version": "3.7.1"}) == ("kiro-cli",)


@pytest.mark.parametrize(
    "names",
    [
        None,
        [],
        ["kiro-cli", "kiro-cli"],
        ["kiro-cli-chat"],
        ["kiro-cli", "../bad"],
        ["kiro-cli", 1],
    ],
)
def test_invalid_executable_layout_fails(names):
    with pytest.raises(ValueError, match="safe executable names"):
        installer.required_binaries({"version": "3.7.1", "binaries": names})


def test_upgrade_replaces_legacy_companions_after_verification(release, tmp_path):
    archive, package, _ = release
    output = tmp_path / "managed-install"
    (output / "bin").mkdir(parents=True)
    for name in ("kiro-cli", "kiro-cli-chat", "kiro-cli-term"):
        (output / "bin" / name).write_text("old")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "version": "99.1.0",
                "engine": "v3",
                "binaries": ["kiro-cli"],
                "packages": {"arm64": {**package, "url": "https://example.com/kiro.tar.gz"}},
            }
        )
    )
    installer.fetch("99.1.0", "arm64", output, archive, manifest)
    assert {p.name for p in (output / "bin").iterdir()} == {"kiro-cli"}
    assert (output / "bin/kiro-cli").read_bytes() == b"test executable kiro-cli"
    assert set(json.loads((output / "provenance.json").read_text())["binaries"]) == {"kiro-cli"}


def test_missing_declared_executable_preserves_previous_install(release, tmp_path):
    archive, package, _ = release
    output = tmp_path / "install"
    (output / "bin").mkdir(parents=True)
    old = output / "bin/kiro-cli"
    old.write_text("previous executable")
    provenance = output / "provenance.json"
    provenance.write_text("previous provenance")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "version": "99.1.0",
                "binaries": ["kiro-cli", "kiro-cli-chat"],
                "packages": {"arm64": {**package, "url": "https://example.com/kiro.tar.gz"}},
            }
        )
    )
    with pytest.raises(KeyError, match="kiro-cli-chat"):
        installer.fetch("99.1.0", "arm64", output, archive, manifest)
    assert old.read_text() == "previous executable"
    assert provenance.read_text() == "previous provenance"


def test_failed_provenance_publication_restores_previous_binaries(release, tmp_path, monkeypatch):
    archive, package, _ = release
    output = tmp_path / "install"
    (output / "bin").mkdir(parents=True)
    for name in ("kiro-cli", "kiro-cli-chat", "kiro-cli-term"):
        (output / "bin" / name).write_text("previous " + name)
    provenance = output / "provenance.json"
    provenance.write_text("previous provenance")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "version": "99.1.0",
                "binaries": ["kiro-cli"],
                "packages": {"arm64": {**package, "url": "https://example.com/kiro.tar.gz"}},
            }
        )
    )
    real_replace = Path.replace

    def fail_provenance(self, target):
        if target == provenance:
            raise OSError("simulated publication failure")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", fail_provenance)
    with pytest.raises(OSError, match="publication failure"):
        installer.fetch("99.1.0", "arm64", output, archive, manifest)
    assert {p.name for p in (output / "bin").iterdir()} == {
        "kiro-cli",
        "kiro-cli-chat",
        "kiro-cli-term",
    }
    assert (output / "bin/kiro-cli").read_text() == "previous kiro-cli"
    assert provenance.read_text() == "previous provenance"
