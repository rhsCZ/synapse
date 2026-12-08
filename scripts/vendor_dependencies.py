#!/usr/bin/env python3

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import time
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
import urllib.request
import zipfile
from pathlib import Path


DEFAULT_POETRY_VERSION = "2.1.1"
POETRY_PLUGIN_EXPORT_VERSION = "1.9.0"
DEFAULT_EXPORT_EXTRAS = ["all", "test", "systemd"]
TOOLING_WHEEL_PREFIXES = (
    "mock-",
    "pip-",
    "setuptools-",
    "wheel-",
    "poetry-",
    "poetry_core-",
    "poetry_plugin_export-",
)
BINARY_VENDOR_SUFFIXES = {
    ".a",
    ".bin",
    ".blb",
    ".crt",
    ".der",
    ".dll",
    ".dylib",
    ".exe",
    ".key",
    ".lib",
    ".o",
    ".p8",
    ".png",
    ".so",
}
CARGO_EXECUTABLE = Path("/usr/lib/rust-1.96/bin/cargo") if Path("/usr/lib/rust-1.96/bin/cargo").exists() else Path("cargo")


def run(command: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None) -> None:
    print("+", " ".join(command))
    subprocess.run(command, cwd=cwd, env=env, check=True)


def run_result(command: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    print("+", " ".join(command))
    return subprocess.run(command, cwd=cwd, env=env, text=True)


def run_capture(command: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    print("+", " ".join(command))
    result = subprocess.run(
        command,
        cwd=cwd,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    if result.stdout:
        print(result.stdout, end="")
    return result


def venv_executable(venv_dir: Path, name: str) -> Path:
    scripts_dir = venv_dir / "Scripts"
    if scripts_dir.exists():
        suffix = ".exe" if name == "python" else ".exe"
        candidate = scripts_dir / f"{name}{suffix}"
        if candidate.exists():
            return candidate

    bin_dir = venv_dir / "bin"
    return bin_dir / name


def download_file(url: str, destination: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "synapse-launchpad-packaging"})
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request) as response, destination.open("wb") as handle:
                shutil.copyfileobj(response, handle)
            return
        except Exception as exc:
            last_error = exc
            destination.unlink(missing_ok=True)
            if attempt < 2:
                time.sleep(1 + attempt)
                continue
            if os.name != "nt":
                raise

    run(
        [
            "powershell",
            "-NoProfile",
            "-Command",
            f"Invoke-WebRequest -Uri '{url}' -OutFile '{destination}'",
        ]
    )
    if last_error is not None and not destination.exists():
        raise last_error


def fetch_json(url: str) -> dict | None:
    request = urllib.request.Request(url, headers={"User-Agent": "synapse-launchpad-packaging"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request) as response:
                return json.load(response)
        except Exception:
            if attempt < 2:
                time.sleep(1 + attempt)
                continue
            if os.name != "nt":
                return None

    with tempfile.TemporaryDirectory() as temp_dir_name:
        temp_path = Path(temp_dir_name) / "payload.json"
        run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                f"Invoke-WebRequest -Uri '{url}' -OutFile '{temp_path}'",
            ]
        )
        return json.loads(temp_path.read_text(encoding="utf-8"))


def parse_wheel_requirement(filename: str) -> tuple[str, str] | None:
    if not filename.endswith(".whl"):
        return None

    parts = filename[:-4].split("-")
    if len(parts) < 5:
        return None

    distribution = "-".join(parts[:-4]).replace("_", "-")
    version = parts[-4].replace("_", "-")
    if not distribution or not version:
        return None

    return distribution, version


def extract_requirement_name(requirement: str) -> str:
    token = requirement.strip().split(";", 1)[0].strip()
    for separator in ("[", "<", ">", "=", "!", "~", " "):
        token = token.split(separator, 1)[0]
    return token.replace("_", "-").strip()


def is_universal_wheel(path: Path) -> bool:
    return path.name.endswith("none-any.whl")


def prune_platform_wheels_for_requirement(wheel_dir: Path, package_name: str, version: str) -> None:
    prefixes = (
        f"{package_name.replace('-', '_')}-{version.replace('-', '_')}-",
        f"{package_name.replace('-', '_')}-{version}-",
        f"{package_name}-{version.replace('-', '_')}-",
        f"{package_name}-{version}-",
    )
    for path in wheel_dir.iterdir():
        if not path.is_file() or path.suffix != ".whl":
            continue
        if not path.name.startswith(prefixes):
            continue
        if is_universal_wheel(path):
            continue
        path.unlink()


def download_sdist_from_pypi(package_name: str, version: str, wheel_dir: Path) -> Path | None:
    normalized = package_name.replace("_", "-")
    url = f"https://pypi.org/pypi/{normalized}/{version}/json"
    payload = fetch_json(url)
    if payload is None:
        return None

    urls = payload.get("urls", [])
    for artifact in urls:
        if artifact.get("packagetype") != "sdist":
            continue

        filename = artifact.get("filename")
        download_url = artifact.get("url")
        if not filename or not download_url:
            continue

        destination = wheel_dir / filename
        download_file(download_url, destination)
        return destination

    return None


def download_sdist_with_pip(python: str, wheel_dir: Path, package_name: str, version: str) -> Path | None:
    before = set(wheel_dir.iterdir())
    requirement = f"{package_name}=={version}"
    result = run_result(
        [
            python,
            "-m",
            "pip",
            "download",
            "--dest",
            str(wheel_dir),
            "--no-deps",
            "--no-binary=:all:",
            requirement,
        ]
    )
    if result.returncode != 0:
        return None

    for path in wheel_dir.iterdir():
        if path in before or not path.is_file():
            continue
        if path.name.endswith(".tar.gz") or path.suffix == ".zip":
            return path

    return None


def parse_exported_requirements(requirements_path: Path) -> list[tuple[str, str]]:
    logical_lines: list[str] = []
    current = ""

    for raw_line in requirements_path.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        if stripped.endswith("\\"):
            current += stripped[:-1].rstrip() + " "
            continue

        current += stripped
        logical_lines.append(current)
        current = ""

    if current:
        logical_lines.append(current)

    requirements: list[tuple[str, str]] = []
    for line in logical_lines:
        base = line.split(" --hash=", 1)[0].split(";", 1)[0].strip()
        if "==" not in base:
            continue

        package_name, version = base.split("==", 1)
        package_name = package_name.strip()
        version = version.strip()
        if package_name and version:
            requirements.append((package_name, version))

    return requirements


def download_exact_requirement(python: str, wheel_dir: Path, package_name: str, version: str) -> None:
    requirement = f"{package_name}=={version}"
    result = run_result(
        [
            python,
            "-m",
            "pip",
            "download",
            "--dest",
            str(wheel_dir),
            "--no-deps",
            "--only-binary=:all:",
            requirement,
        ]
    )
    if result.returncode == 0:
        return

    source_artifact = download_sdist_from_pypi(package_name, version, wheel_dir)
    if source_artifact is None:
        source_artifact = download_sdist_with_pip(python, wheel_dir, package_name, version)
    if source_artifact is not None:
        return

    raise subprocess.CalledProcessError(result.returncode, result.args)


def download_exported_requirements(python: str, requirements_path: Path, wheel_dir: Path) -> None:
    for package_name, version in parse_exported_requirements(requirements_path):
        download_exact_requirement(python, wheel_dir, package_name, version)


def download_build_requirement(python: str, wheel_dir: Path, requirement: str) -> None:
    requirement_name = extract_requirement_name(requirement)
    before = set(wheel_dir.iterdir())
    binary_result = run_result(
        [
            python,
            "-m",
            "pip",
            "download",
            "--dest",
            str(wheel_dir),
            "--no-deps",
            "--only-binary=:all:",
            requirement,
        ]
    )
    if binary_result.returncode == 0:
        downloaded = [path for path in wheel_dir.iterdir() if path not in before and path.is_file()]
        platform_wheels = [path for path in downloaded if path.suffix == ".whl" and not is_universal_wheel(path)]
        if platform_wheels:
            source_result = run_result(
                [
                    python,
                    "-m",
                    "pip",
                    "download",
                    "--dest",
                    str(wheel_dir),
                    "--no-deps",
                    "--no-binary=:all:",
                    requirement,
                ]
            )
            if source_result.returncode != 0:
                raise subprocess.CalledProcessError(source_result.returncode, source_result.args)
            for wheel_path in platform_wheels:
                wheel_path.unlink(missing_ok=True)
        return

    source_result = run_result(
        [
            python,
            "-m",
            "pip",
            "download",
            "--dest",
            str(wheel_dir),
            "--no-deps",
            "--no-binary=:all:",
            requirement,
        ]
    )
    if source_result.returncode == 0:
        return

    raise subprocess.CalledProcessError(source_result.returncode, source_result.args)


def read_pyproject_from_sdist(artifact_path: Path) -> dict | None:
    if artifact_path.name.endswith(".tar.gz"):
        with tarfile.open(artifact_path, "r:gz") as archive:
            members = [member for member in archive.getmembers() if member.name.endswith("/pyproject.toml") or member.name == "pyproject.toml"]
            if not members:
                return None
            fileobj = archive.extractfile(members[0])
            if fileobj is None:
                return None
            return tomllib.loads(fileobj.read().decode("utf-8"))

    if artifact_path.suffix == ".zip":
        with zipfile.ZipFile(artifact_path) as archive:
            members = [name for name in archive.namelist() if name.endswith("/pyproject.toml") or name == "pyproject.toml"]
            if not members:
                return None
            return tomllib.loads(archive.read(members[0]).decode("utf-8"))

    return None


def extract_sdist(artifact_path: Path, destination: Path) -> Path:
    destination.mkdir(parents=True, exist_ok=True)

    if artifact_path.name.endswith(".tar.gz"):
        with tarfile.open(artifact_path, "r:gz") as archive:
            archive.extractall(destination)
    elif artifact_path.suffix == ".zip":
        with zipfile.ZipFile(artifact_path) as archive:
            archive.extractall(destination)
    else:
        raise ValueError(f"Unsupported sdist format: {artifact_path}")

    extracted_dirs = [path for path in destination.iterdir() if path.is_dir()]
    if len(extracted_dirs) != 1:
        raise RuntimeError(f"Expected one extracted directory in {destination}, found {len(extracted_dirs)}")

    return extracted_dirs[0]


def discover_build_requirements(artifact_path: Path) -> list[str]:
    pyproject = read_pyproject_from_sdist(artifact_path)
    if pyproject is None:
        return ["setuptools", "wheel"]

    build_system = pyproject.get("build-system", {})
    requires = build_system.get("requires")
    if not requires:
        return ["setuptools", "wheel"]

    return [str(requirement) for requirement in requires]


def recursive_vendor_build_requirements(python: str, wheel_dir: Path, vendor_dir: Path) -> None:
    build_requirements: list[str] = []
    seen_requirements: set[str] = set()
    inspected_sdists: set[Path] = set()

    while True:
        sdists = [
            path for path in wheel_dir.iterdir()
            if path.is_file() and (path.name.endswith(".tar.gz") or path.suffix == ".zip")
        ]
        pending_sdists = [path for path in sdists if path not in inspected_sdists]
        if not pending_sdists:
            break

        new_requirements: list[str] = []
        for artifact_path in pending_sdists:
            inspected_sdists.add(artifact_path)
            for requirement in discover_build_requirements(artifact_path):
                if requirement in seen_requirements:
                    continue
                seen_requirements.add(requirement)
                build_requirements.append(requirement)
                new_requirements.append(requirement)

        if not new_requirements:
            continue

        temp_requirements = vendor_dir / ".build-requirements.in"
        temp_requirements.write_text(
            "".join(f"{requirement}\n" for requirement in new_requirements),
            encoding="utf-8",
            newline="\n",
        )
        for requirement in new_requirements:
            download_build_requirement(python, wheel_dir, requirement)
        newly_downloaded = [
            path
            for path in wheel_dir.iterdir()
            if path not in inspected_sdists and path.is_file()
        ]
        replace_platform_wheels_with_sdists(python, wheel_dir, newly_downloaded)
        temp_requirements.unlink(missing_ok=True)

    build_requirements_path = vendor_dir / "build-requirements.txt"
    build_requirements_path.write_text(
        "".join(f"{requirement}\n" for requirement in dict.fromkeys(build_requirements)),
        encoding="utf-8",
        newline="\n",
    )


def replace_platform_wheels_with_sdists(python: str, wheel_dir: Path, artifact_paths: list[Path]) -> None:
    for artifact_path in artifact_paths:
        if artifact_path.suffix != ".whl":
            continue
        if artifact_path.name.endswith("none-any.whl"):
            continue
        if artifact_path.name.startswith(TOOLING_WHEEL_PREFIXES):
            continue

        requirement = parse_wheel_requirement(artifact_path.name)
        if requirement is None:
            continue

        package_name, version = requirement
        source_artifact = download_sdist_from_pypi(package_name, version, wheel_dir)
        if source_artifact is None:
            source_artifact = download_sdist_with_pip(python, wheel_dir, package_name, version)
        if source_artifact is not None:
            artifact_path.unlink(missing_ok=True)


def vendor_cargo_dependencies(source_dir: Path, cargo_vendor_dir: Path, wheel_dir: Path) -> None:
    # Extract outside the source tree to avoid inheriting its Cargo workspace.
    with tempfile.TemporaryDirectory() as temp_dir_name:
        temp_dir = Path(temp_dir_name)
        command = [str(CARGO_EXECUTABLE), "vendor", "--locked", "--versioned-dirs"]

        for artifact_path in sorted(wheel_dir.iterdir()):
            if not artifact_path.is_file():
                continue
            if not (artifact_path.name.endswith(".tar.gz") or artifact_path.suffix == ".zip"):
                continue

            extract_dir = temp_dir / artifact_path.name.removesuffix(".tar.gz").removesuffix(".zip")
            extracted_root = extract_sdist(artifact_path, extract_dir)
            lockfiles_before = {
                path: path.read_bytes() for path in extracted_root.rglob("Cargo.lock")
            }
            for cargo_toml in sorted(extracted_root.rglob("Cargo.toml")):
                cargo_lock = cargo_toml.with_name("Cargo.lock")
                if not cargo_lock.exists():
                    continue
                # Resolve stale sdist lockfiles during online preparation, before
                # the combined, strictly locked vendor operation.
                run(
                    [str(CARGO_EXECUTABLE), "update", "--workspace",
                     "--manifest-path", str(cargo_toml)],
                    cwd=extracted_root,
                )
                command.extend(["--sync", str(cargo_toml)])

            if any(path.read_bytes() != content for path, content in lockfiles_before.items()):
                print(f"Persisting updated Cargo lockfiles in {artifact_path.name}")
                replacement = extract_dir / artifact_path.name
                if artifact_path.suffix == ".zip":
                    with zipfile.ZipFile(replacement, "w", zipfile.ZIP_DEFLATED) as archive:
                        for path in sorted(extracted_root.rglob("*")):
                            archive.write(path, path.relative_to(extract_dir))
                else:
                    with tarfile.open(replacement, "w:gz") as archive:
                        archive.add(extracted_root, arcname=extracted_root.relative_to(extract_dir))
                # Stage on the destination filesystem before atomic replacement.
                with tempfile.NamedTemporaryFile(dir=wheel_dir, delete=False) as staged:
                    staged_path = Path(staged.name)
                try:
                    shutil.copyfile(replacement, staged_path)
                    staged_path.replace(artifact_path)
                finally:
                    staged_path.unlink(missing_ok=True)

        command.append(str(cargo_vendor_dir))
        run(command, cwd=source_dir)


def sha256_hex(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def update_cargo_checksum(crate_dir: Path, relative_paths: list[str]) -> None:
    checksum_path = crate_dir / ".cargo-checksum.json"
    if not checksum_path.exists():
        return

    checksum_data = json.loads(checksum_path.read_text(encoding="utf-8"))
    files = checksum_data.setdefault("files", {})
    for relative_path in relative_paths:
        files[relative_path] = sha256_hex(crate_dir / relative_path)
    checksum_path.write_text(
        json.dumps(checksum_data, separators=(",", ":")),
        encoding="utf-8",
        newline="\n",
    )


def apply_replacements(path: Path, replacements: list[tuple[str, str]]) -> bool:
    original = path.read_text(encoding="utf-8")
    updated = original
    changed = False
    for before, after in replacements:
        if before not in updated:
            continue
        updated = updated.replace(before, after, 1)
        changed = True

    if not changed or updated == original:
        return False

    path.write_text(updated, encoding="utf-8", newline="\n")
    return True


def patch_target_lexicon_riscv64a23(crate_dir: Path) -> None:
    targets_path = crate_dir / "src" / "targets.rs"
    if not targets_path.exists():
        return

    original = targets_path.read_text(encoding="utf-8")
    if 'Riscv64a23 => Cow::Borrowed("riscv64a23")' in original:
        return

    updated = original
    replacements = [
        (
            "pub enum Riscv64Architecture {\n"
            "    Riscv64,\n"
            "    Riscv64gc,\n"
            "    Riscv64imac,\n"
            "}\n",
            "pub enum Riscv64Architecture {\n"
            "    Riscv64,\n"
            "    Riscv64gc,\n"
            "    Riscv64imac,\n"
            "    Riscv64a23,\n"
            "}\n",
        ),
        (
            '            Riscv64gc => Cow::Borrowed("riscv64gc"),\n'
            '            Riscv64imac => Cow::Borrowed("riscv64imac"),\n',
            '            Riscv64gc => Cow::Borrowed("riscv64gc"),\n'
            '            Riscv64imac => Cow::Borrowed("riscv64imac"),\n'
            '            Riscv64a23 => Cow::Borrowed("riscv64a23"),\n',
        ),
        (
            '            "riscv64gc" => Riscv64gc,\n'
            '            "riscv64imac" => Riscv64imac,\n',
            '            "riscv64gc" => Riscv64gc,\n'
            '            "riscv64imac" => Riscv64imac,\n'
            '            "riscv64a23" => Riscv64a23,\n',
        ),
        (
            '            "riscv64gc-unknown-linux-gnu",\n'
            '            "riscv64gc-unknown-linux-musl",\n',
            '            "riscv64gc-unknown-linux-gnu",\n'
            '            "riscv64a23-unknown-linux-gnu",\n'
            '            "riscv64gc-unknown-linux-musl",\n',
        ),
    ]

    for before, after in replacements:
        if before not in updated:
            raise RuntimeError(f"Unable to patch {targets_path}: expected snippet not found")
        updated = updated.replace(before, after, 1)

    if updated == original:
        return

    targets_path.write_text(updated, encoding="utf-8", newline="\n")
    update_cargo_checksum(crate_dir, ["src/targets.rs"])


def patch_cc_riscv64a23(crate_dir: Path) -> None:
    updated_paths: list[str] = []
    replacements = {
        "src/lib.rs": [
            (
                '                    "riscv64gc-unknown-linux-gnu" => Some("riscv64-linux-gnu"),\n',
                '                    "riscv64gc-unknown-linux-gnu" => Some("riscv64-linux-gnu"),\n'
                '                    "riscv64a23-unknown-linux-gnu" => Some("riscv64-linux-gnu"),\n',
            ),
        ],
        "src/target/generated.rs": [
            (
                '    ("riscv64gc-unknown-freebsd", "riscv64-unknown-freebsd"),\n',
                '    ("riscv64a23-unknown-linux-gnu", "riscv64-unknown-linux-gnu"),\n'
                '    ("riscv64gc-unknown-freebsd", "riscv64-unknown-freebsd"),\n',
            ),
        ],
        "src/target_info.rs": [
            (
                '    ("riscv64gc", "riscv64"),\n',
                '    ("riscv64gc", "riscv64"),\n'
                '    ("riscv64a23", "riscv64"),\n',
            ),
        ],
    }

    for relative_path, file_replacements in replacements.items():
        path = crate_dir / relative_path
        if not path.exists():
            continue

        original = path.read_text(encoding="utf-8")
        if "riscv64a23" in original:
            continue

        updated = original
        changed = False
        for before, after in file_replacements:
            if before in updated:
                updated = updated.replace(before, after, 1)
                changed = True

        if not changed or updated == original:
            continue

        path.write_text(updated, encoding="utf-8", newline="\n")
        updated_paths.append(relative_path)

    if updated_paths:
        update_cargo_checksum(crate_dir, updated_paths)


def patch_ahash_riscv64a23(crate_dir: Path) -> None:
    build_rs = crate_dir / "build.rs"
    if not build_rs.exists():
        return
    if 'arch.eq_ignore_ascii_case("riscv64a23")' in build_rs.read_text(encoding="utf-8"):
        return

    if apply_replacements(
        build_rs,
        [
            (
                '        || arch.eq_ignore_ascii_case("riscv64gc")\n',
                '        || arch.eq_ignore_ascii_case("riscv64gc")\n'
                '        || arch.eq_ignore_ascii_case("riscv64a23")\n',
            ),
        ],
    ):
        update_cargo_checksum(crate_dir, ["build.rs"])


def patch_cargo_zigbuild_riscv64a23(crate_dir: Path) -> None:
    zig_rs = crate_dir / "src" / "zig.rs"
    if not zig_rs.exists():
        return
    if '"riscv64a23"' in zig_rs.read_text(encoding="utf-8"):
        return

    if apply_replacements(
        zig_rs,
        [
            (
                '                "riscv64gc" => "generic_rv64+m+a+f+d+c",\n',
                '                "riscv64gc" => "generic_rv64+m+a+f+d+c",\n'
                '                "riscv64a23" => "generic_rv64+m+a+f+d+c",\n',
            ),
            (
                '                "riscv64gc" => "riscv64",\n',
                '                "riscv64gc" => "riscv64",\n'
                '                "riscv64a23" => "riscv64",\n',
            ),
        ],
    ):
        update_cargo_checksum(crate_dir, ["src/zig.rs"])


def patch_libc_riscv64a23(crate_dir: Path) -> None:
    cargo_toml = crate_dir / "Cargo.toml"
    if not cargo_toml.exists():
        return
    if '"riscv64a23-unknown-linux-gnu"' in cargo_toml.read_text(encoding="utf-8"):
        return

    if apply_replacements(
        cargo_toml,
        [
            (
                '    "riscv64gc-unknown-linux-gnu",\n',
                '    "riscv64gc-unknown-linux-gnu",\n'
                '    "riscv64a23-unknown-linux-gnu",\n',
            ),
        ],
    ):
        update_cargo_checksum(crate_dir, ["Cargo.toml"])


def patch_vendored_target_lexicons(cargo_vendor_dir: Path) -> None:
    for crate_dir in sorted(cargo_vendor_dir.glob("target-lexicon-*")):
        if crate_dir.is_dir():
            patch_target_lexicon_riscv64a23(crate_dir)


def patch_vendored_cc_crates(cargo_vendor_dir: Path) -> None:
    for crate_dir in sorted(cargo_vendor_dir.glob("cc-*")):
        if crate_dir.is_dir():
            patch_cc_riscv64a23(crate_dir)


def patch_vendored_ahash_crates(cargo_vendor_dir: Path) -> None:
    for crate_dir in sorted(cargo_vendor_dir.glob("ahash-*")):
        if crate_dir.is_dir():
            patch_ahash_riscv64a23(crate_dir)


def patch_vendored_cargo_zigbuild_crates(cargo_vendor_dir: Path) -> None:
    for crate_dir in sorted(cargo_vendor_dir.glob("cargo-zigbuild-*")):
        if crate_dir.is_dir():
            patch_cargo_zigbuild_riscv64a23(crate_dir)


def patch_vendored_libc_crates(cargo_vendor_dir: Path) -> None:
    for crate_dir in sorted(cargo_vendor_dir.glob("libc-*")):
        if crate_dir.is_dir():
            patch_libc_riscv64a23(crate_dir)


def sanitize_rust_source_for_audit(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    lines = text.splitlines()
    sanitized: list[str] = []
    pending_test = False
    skipping_test = False
    brace_depth = 0

    for line in lines:
        stripped = line.strip()
        if skipping_test:
            brace_depth += line.count("{") - line.count("}")
            if brace_depth <= 0:
                skipping_test = False
            continue

        if stripped.startswith("#[test") or stripped.startswith("#[tokio::test"):
            pending_test = True
            continue
        if pending_test and stripped.startswith("#["):
            continue
        if pending_test and "fn " in stripped:
            skipping_test = True
            brace_depth = line.count("{") - line.count("}")
            pending_test = False
            if brace_depth <= 0:
                skipping_test = False
            continue
        if pending_test and stripped and not stripped.startswith("#["):
            pending_test = False

        sanitized.append(re.sub(r"//.*", "", line))

    return "\n".join(sanitized)


def sanitize_text_for_audit(path: Path, text: str) -> str:
    if path.suffix == ".rs":
        return sanitize_rust_source_for_audit(text)
    if path.suffix in {".toml", ".lock"}:
        return re.sub(r"#.*", "", text)
    return text


def audit_vendored_riscv_aliases(cargo_vendor_dir: Path, report_path: Path) -> None:
    ignored_suffixes = {
        ".a",
        ".bin",
        ".gif",
        ".jpg",
        ".jpeg",
        ".json",
        ".lock",
        ".pdf",
        ".png",
        ".svg",
        ".toml.orig",
    }
    ignored_names = {
        ".cargo-checksum.json",
        "CHANGELOG.md",
        "README.md",
    }
    ignored_parts = {
        ".github",
        "examples",
        "tests",
    }

    offenders: dict[str, list[str]] = {}
    for path in sorted(cargo_vendor_dir.rglob("*")):
        if not path.is_file():
            continue
        if path.name in ignored_names:
            continue
        if any(part in ignored_parts for part in path.parts):
            continue
        if any(path.name.endswith(suffix) for suffix in ignored_suffixes):
            continue

        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue

        text = sanitize_text_for_audit(path, text)
        if "riscv64gc" not in text or "riscv64a23" in text:
            continue

        relative_path = path.relative_to(cargo_vendor_dir)
        crate_name = relative_path.parts[0]
        offenders.setdefault(crate_name, []).append(relative_path.as_posix())

    report_path.write_text(
        json.dumps(
            {
                "missing_riscv64a23_alias": [
                    {"crate": crate_name, "files": files}
                    for crate_name, files in sorted(offenders.items())
                ]
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )


def read_poetry_version(source_dir: Path) -> str:
    metadata_path = source_dir / "debian" / ".packaging-info.json"
    if not metadata_path.exists():
        return DEFAULT_POETRY_VERSION

    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    return metadata.get("poetry_version", DEFAULT_POETRY_VERSION)


def read_export_extras(source_dir: Path) -> list[str]:
    metadata_path = source_dir / "debian" / ".packaging-info.json"
    if not metadata_path.exists():
        return DEFAULT_EXPORT_EXTRAS

    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    extras = metadata.get("export_extras", DEFAULT_EXPORT_EXTRAS)
    return [str(extra) for extra in extras]


def export_requirements_with_poetry(poetry: str, source_dir: Path, export_extras: list[str], requirements_path: Path) -> None:
    export_command = [poetry, "export"]
    for extra in export_extras:
        export_command.extend(["--extras", extra])
    export_command.extend(["-o", str(requirements_path)])

    result = run_capture(export_command, cwd=source_dir)
    if result.returncode == 0:
        return

    output = result.stdout or ""
    if "pyproject.toml changed significantly since poetry.lock was last generated" not in output:
        raise subprocess.CalledProcessError(result.returncode, export_command)

    print("poetry.lock is outdated for the current pyproject.toml; regenerating lock file and retrying export.")
    run([poetry, "lock", "--no-interaction"], cwd=source_dir)

    retry = run_capture(export_command, cwd=source_dir)
    if retry.returncode != 0:
        raise subprocess.CalledProcessError(retry.returncode, export_command)


def looks_binary(path: Path) -> bool:
    if path.suffix in BINARY_VENDOR_SUFFIXES:
        return True

    with path.open("rb") as handle:
        return b"\0" in handle.read(4096)


def update_include_binaries(source_dir: Path) -> None:
    cargo_vendor_dir = source_dir / "vendor" / "cargo"
    include_binaries_path = source_dir / "debian" / "source" / "include-binaries"

    binary_paths: list[str] = []
    if cargo_vendor_dir.exists():
        for path in sorted(cargo_vendor_dir.rglob("*")):
            if not path.is_file():
                continue
            if looks_binary(path):
                binary_paths.append(path.relative_to(source_dir).as_posix())

    if binary_paths:
        include_binaries_path.parent.mkdir(parents=True, exist_ok=True)
        include_binaries_path.write_text(
            "".join(f"{relative_path}\n" for relative_path in binary_paths),
            encoding="utf-8",
            newline="\n",
        )
    else:
        include_binaries_path.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-dir", required=True)
    parser.add_argument("--python", default="python3")
    parser.add_argument("--skip-cargo", action="store_true")
    parser.add_argument("--refresh-include-binaries-only", action="store_true")
    args = parser.parse_args()

    source_dir = Path(args.source_dir).resolve()
    vendor_dir = source_dir / "vendor"
    wheel_dir = vendor_dir / "wheels"
    cargo_vendor_dir = vendor_dir / "cargo"
    requirements_path = vendor_dir / "exported_requirements.txt"
    poetry_version = read_poetry_version(source_dir)
    export_extras = read_export_extras(source_dir)

    if args.refresh_include_binaries_only:
        update_include_binaries(source_dir)
        print(source_dir)
        return 0

    if vendor_dir.exists():
        shutil.rmtree(vendor_dir)
    wheel_dir.mkdir(parents=True, exist_ok=True)
    cargo_vendor_dir.mkdir(parents=True, exist_ok=True)

    (vendor_dir / "poetry-version.txt").write_text(poetry_version + "\n", encoding="utf-8", newline="\n")
    (vendor_dir / "export-extras.json").write_text(json.dumps(export_extras) + "\n", encoding="utf-8", newline="\n")

    run(
        [
            args.python,
            "-m",
            "pip",
            "download",
            "--dest",
            str(wheel_dir),
            "mock",
            "pip",
            "setuptools",
            "wheel",
            f"poetry=={poetry_version}",
            f"poetry-plugin-export=={POETRY_PLUGIN_EXPORT_VERSION}",
        ]
    )

    with tempfile.TemporaryDirectory() as temp_dir_name:
        temp_dir = Path(temp_dir_name)
        venv_dir = temp_dir / "poetry-venv"

        run([args.python, "-m", "venv", str(venv_dir)])

        venv_python = venv_executable(venv_dir, "python")
        run(
            [
                str(venv_python),
                "-m",
                "pip",
                "install",
                "--no-index",
                "--find-links",
                str(wheel_dir),
                f"poetry=={poetry_version}",
                f"poetry-plugin-export=={POETRY_PLUGIN_EXPORT_VERSION}",
            ]
        )
        export_requirements_with_poetry(
            str(venv_executable(venv_dir, "poetry")),
            source_dir,
            export_extras,
            requirements_path,
        )

    existing_artifacts = set(wheel_dir.iterdir())
    download_exported_requirements(args.python, requirements_path, wheel_dir)
    downloaded_artifacts = [path for path in wheel_dir.iterdir() if path not in existing_artifacts]
    replace_platform_wheels_with_sdists(args.python, wheel_dir, downloaded_artifacts)
    recursive_vendor_build_requirements(args.python, wheel_dir, vendor_dir)

    cargo_lock = source_dir / "Cargo.lock"
    if args.skip_cargo:
        print("Skipping cargo vendor as requested.")
    elif cargo_lock.exists():
        vendor_cargo_dependencies(source_dir, cargo_vendor_dir, wheel_dir)
        patch_vendored_ahash_crates(cargo_vendor_dir)
        patch_vendored_cargo_zigbuild_crates(cargo_vendor_dir)
        patch_vendored_cc_crates(cargo_vendor_dir)
        patch_vendored_libc_crates(cargo_vendor_dir)
        patch_vendored_target_lexicons(cargo_vendor_dir)
        audit_vendored_riscv_aliases(cargo_vendor_dir, vendor_dir / "riscv64a23-audit.json")
    else:
        print("Cargo.lock not found, skipping cargo vendor.")

    update_include_binaries(source_dir)

    print(source_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
