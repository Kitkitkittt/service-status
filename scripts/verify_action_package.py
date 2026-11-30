"""Verify a composed GitHub action package against an independently bound manifest.

Execution premise: a trusted review of an isolated checkout. No enforcement is
made against concurrent writers; the caller must keep the package immutable
while this gate runs.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys

EXPECTED_FILES = ("action.yml", "dist/index.js")
CHUNK_SIZE = 1 << 20
SHA256 = re.compile(r"[0-9a-f]{64}")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha256_digest(hex_value, label):
    require(type(hex_value) is str and SHA256.fullmatch(hex_value), f"{label} must be 64 lowercase hex")
    return hex_value


def manifest_digest(raw):
    digest = hashlib.sha256()
    digest.update(raw)
    return digest.hexdigest()


def object_pairs(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def manifest_path(key):
    require(type(key) is str and key, "manifest file name must be a non-empty string")
    require("\\" not in key and not any(ord(c) < 0x20 or ord(c) == 0x7F for c in key),
            f"invalid manifest path {key!r}")
    parts = key.split("/")
    require(all(part not in ("", ".", "..") for part in parts),
            f"invalid manifest path {key!r}")
    return "/".join(parts)


def read_manifest(path, expected_digest):
    """Read manifest bytes once; bind their hash before interpreting their text."""
    try:
        require(path.is_file(), "manifest is not a regular file")
        raw = path.read_bytes()
    except OSError as error:
        raise ValueError(f"cannot read manifest: {error.strerror}") from error
    observed = manifest_digest(raw)
    require(observed == expected_digest, f"manifest SHA-256 {observed} != expected {expected_digest}")
    try:
        text = raw.decode("utf-8")

        def bad_constant(value):
            raise ValueError(f"invalid JSON constant {value}")

        document = json.loads(text, object_pairs_hook=object_pairs,
                              parse_constant=bad_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        raise ValueError(f"invalid UTF-8 JSON manifest: {error}") from error
    require(type(document) is dict and set(document) == {"schemaVersion", "files"},
            "manifest must contain exactly schemaVersion and files")
    require(type(document["schemaVersion"]) is int and document["schemaVersion"] == 1,
            "schemaVersion must be 1")
    files = document["files"]
    require(type(files) is dict, "files must be an object")
    declared = {}
    for key, value in files.items():
        path_key = manifest_path(key)
        require(path_key not in declared, f"duplicate manifest path {key!r}")
        declared[path_key] = sha256_digest(value, f"SHA-256 for {key!r}")
    require(all(name in declared for name in EXPECTED_FILES),
            "manifest must declare action.yml and dist/index.js")
    return observed, declared


def hash_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def package_files(root):
    """Walk without following links; every child must be a directory or regular file."""
    actual = {}
    stack = [(root, "")]
    while stack:
        current, relative = stack.pop()
        try:
            entries = sorted(os.scandir(current), key=lambda entry: entry.name)
        except OSError as error:
            raise ValueError(f"cannot read action directory: {error.strerror}") from error
        for entry in entries:
            name = f"{relative}/{entry.name}" if relative else entry.name
            require("\\" not in name and not any(ord(c) < 0x20 or ord(c) == 0x7F for c in name),
                    f"unsupported file name {name!r}")
            try:
                mode = entry.stat(follow_symlinks=False).st_mode
            except OSError as error:
                raise ValueError(f"cannot inspect {name!r}: {error.strerror}") from error
            if stat.S_ISLNK(mode):
                raise ValueError(f"symlink in action package: {name}")
            if stat.S_ISDIR(mode):
                stack.append((Path(entry.path), name))
            elif stat.S_ISREG(mode):
                actual[name] = entry.path
            else:
                raise ValueError(f"special file in action package: {name}")
    return actual


def verify(action_dir, manifest_file, expected_manifest_sha):
    expected_manifest_sha = sha256_digest(expected_manifest_sha, "--sha256")
    require(not action_dir.is_symlink(), "--action must not be a symlink")
    manifest_file = manifest_file.resolve()
    action_dir = action_dir.resolve()
    require(manifest_file != action_dir and action_dir not in manifest_file.parents,
            "manifest must be outside the action directory")
    observed, declared = read_manifest(manifest_file, expected_manifest_sha)
    actual = package_files(action_dir)
    missing = sorted(set(declared) - set(actual))
    extra = sorted(set(actual) - set(declared))
    require(not missing, "missing declared files: " + ", ".join(missing))
    require(not extra, "unexpected files: " + ", ".join(extra))
    for name in sorted(declared):
        try:
            found = hash_file(Path(actual[name]))
        except OSError as error:
            raise ValueError(f"cannot read {name!r}: {error.strerror}") from error
        require(found == declared[name], f"SHA-256 mismatch for {name}")
    return observed, len(actual)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--action", type=Path, required=True, help="action package directory")
    parser.add_argument("--manifest", type=Path, required=True, help="manifest outside the action directory")
    parser.add_argument("--sha256", required=True, help="expected SHA-256 of the manifest bytes")
    args = parser.parse_args()
    try:
        observed, count = verify(args.action, args.manifest, args.sha256)
    except ValueError as error:
        print(f"VERIFY_FAIL: {error}", file=sys.stderr)
        return 1
    print(f"manifest_sha256={observed} file_count={count}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
