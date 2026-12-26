#!/usr/bin/env python3
# ---
# relationships:
#   implements: package-repository-publishing
# ---

"""Build and hand off a release using the publisher's current rules."""

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path


SCRIPTS = Path(__file__).resolve().parent
PUBLISHER_URL = "https://github.com/wyrd-company/repo.wyrd.foo.git"
REPOSITORY_URL = "https://repo.wyrd.foo"
ARCHITECTURES = ("amd64", "arm64")
FORMATS = ("tar.gz", "deb", "rpm")
APP_ENV = ("REPO_WYRD_FOO_PUBLISHER_APP_ID", "REPO_WYRD_FOO_PUBLISHER_PRIVATE_KEY")


class ReleaseError(ValueError):
    """The release cannot be prepared or submitted."""


def run(*args, cwd=None, env=None, report=False):
    command = subprocess.run(
        args, cwd=cwd, env=env, text=True, capture_output=True, errors="replace"
    )
    if command.returncode:
        if report and command.stdout:
            print(command.stdout.rstrip(), flush=True)
        reason = command.stderr.strip() or command.stdout.strip()
        raise ReleaseError(reason or f"{Path(args[0]).name} exited with status {command.returncode}")
    if report:
        print((command.stdout + command.stderr).strip(), flush=True)
    return command.stdout.strip()


def publisher_pin(workflow):
    marker = "PUBLISHER_CODE_SHA_SENTINEL"
    pin = re.search(rf"(?m)^[ \t]*ref:[ \t]*([0-9a-fA-F]{{40}})[ \t]+#[ \t]*{marker}[ \t]*$", workflow)
    if workflow.count(marker) != 1 or pin is None:
        raise ReleaseError(f"publish.yml on main must have one ref with a 40-hex commit marked {marker}")
    return pin[1].lower()


def checkout_publisher(directory):
    run("git", "init", "--quiet", directory)
    git = ["git", "-C", directory, "-c", "credential.helper="]
    run(*git, "fetch", "--quiet", "--no-tags", "--depth=1", PUBLISHER_URL, "refs/heads/main")
    pin = publisher_pin(run(*git, "show", "FETCH_HEAD:.github/workflows/publish.yml"))
    run(*git, "fetch", "--quiet", "--no-tags", "--depth=1", PUBLISHER_URL, pin)
    run(*git, "checkout", "--quiet", "--detach", pin)
    print(f"Using publisher commit {pin}.", flush=True)


def select_product(products, repository):
    matches = [(name, entry) for name, entry in products.items() if entry["source_repository"] == repository]
    if len(matches) != 1:
        raise ReleaseError(f"Expected one allowlisted product for {repository}; found {[name for name, _ in matches]}.")
    return matches[0]


def check_consumer_path(value, product):
    apt = product["publish"]["apt"]
    expected = {
        "packages": [product["package"]["name"]],
        "architectures": list(ARCHITECTURES),
        "apt": {
            "url": f"{REPOSITORY_URL}/apt",
            "suite": apt["suite"],
            "component": apt["component"],
            "key": f"{REPOSITORY_URL}/pubkey.asc",
        },
        "rpm": {"repository_file": f"{REPOSITORY_URL}/wyrd.repo"},
        "aur": {"packages": [product["publish"]["aur"]["package"]]},
    }
    # The plan can list the two architectures in either order.
    alternate_architectures = expected | {"architectures": list(reversed(ARCHITECTURES))}
    binary_key = {"apt": expected["apt"] | {"key": f"{REPOSITORY_URL}/pubkey.gpg"}}
    if value not in (expected, alternate_architectures, expected | binary_key, alternate_architectures | binary_key):
        raise ReleaseError(
            f"consumer-path expected {json.dumps(expected, sort_keys=True)} "
            f"(APT key may also be {REPOSITORY_URL}/pubkey.gpg); got {json.dumps(value, sort_keys=True)}"
        )


def archive_architecture(path, binary):
    with tarfile.open(path, "r:gz") as archive:
        for member in archive:
            if Path(member.name).as_posix() != binary or not member.isfile():
                continue
            with archive.extractfile(member) as stream:
                header = stream.read(20)
            # ELF64, little endian, current header version, System V or Linux ABI.
            if len(header) != 20 or header[:7] != b"\x7fELF\x02\x01\x01" or header[7] not in (0, 3):
                continue
            # ET_EXEC or ET_DYN (position-independent executable).
            if int.from_bytes(header[16:18], "little") in (2, 3):
                return {62: "amd64", 183: "arm64"}.get(int.from_bytes(header[18:20], "little"))
    return None


def package_architecture(path, format_, name):
    if format_ == "deb":
        query = ["dpkg-deb", "--showformat=${Package}\n${Architecture}\n", "--show", path]
        architectures = {"amd64": "amd64", "arm64": "arm64"}
    else:
        query = ["rpm", "-qp", "--qf", "%{NAME}\n%{ARCH}\n", path]
        architectures = {"x86_64": "amd64", "aarch64": "arm64"}
    try:
        package, architecture = run(*query).splitlines()
    except ValueError as error:
        raise ReleaseError(f"Cannot read {format_} metadata from {path.name}: {error}") from error
    return architectures.get(architecture) if package == name else None


def release_artifacts(files, package, repository, tag):
    checksums = {}
    for line in (files / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        entry = re.fullmatch(r"([0-9a-fA-F]{64}) [ *](.+)", line)
        if entry is not None:
            checksums.setdefault(entry[2], []).append(entry[1].lower())

    artifacts = []
    for format_ in FORMATS:
        candidates = sorted(path for path in files.glob(f"*.{format_}") if path.is_file())
        matches = {arch: [] for arch in ARCHITECTURES}
        for path in candidates:
            if format_ == "tar.gz":
                architecture = archive_architecture(path, package["binary"])
            else:
                architecture = package_architecture(path, format_, package["name"])
            if architecture in matches:
                matches[architecture].append(path)
        for architecture, paths in matches.items():
            if len(paths) != 1:
                raise ReleaseError(
                    f"Expected one {format_} {architecture} file for {package['name']}; "
                    f"found {[path.name for path in paths]}. "
                    f"Inspected {[path.name for path in candidates]}."
                )
            path = paths[0]
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if checksums.get(path.name) != [digest]:
                raise ReleaseError(f"{path.name} must match its single SHA-256 entry in SHA256SUMS.")
            artifacts.append({
                "kind": "archive" if format_ == "tar.gz" else "package",
                "format": format_,
                "os": "linux",
                "arch": architecture,
                "filename": path.name,
                "url": f"https://github.com/{repository}/releases/download/{tag}/{path.name}",
                "sha256": digest,
            })
    return artifacts


def build_manifest(repository, commit, version, tag, files, consumer, allowlist):
    name, product = select_product(allowlist["products"], repository)
    check_consumer_path(consumer, product)
    return {
        "schema_version": 1,
        "product": name,
        "version": version,
        "tag": tag,
        "source": {"repository": repository, "commit": commit},
        "package": product["package"],
        "publish": product["publish"],
        "artifacts": release_artifacts(files, product["package"], repository, tag),
    }


def publication_command(work, *args):
    return run(sys.executable, work / "publisher/scripts/repository.py", *args, cwd=work)


def stage_inbox(work):
    inbox = work / "inbox"
    run("git", "-c", "credential.helper=", "clone", "--quiet", "--single-branch",
        "--branch", "release-manifests", PUBLISHER_URL, inbox, cwd=work)
    state, path = publication_command(work, "submit", work / "manifest.json", inbox).split("\t")
    if state not in ("created", "unchanged"):
        raise ReleaseError(f"Unexpected release-manifest submission state: {state}")
    return inbox, state, path


def inbox_commit(work, inbox, path):
    output = work / "inbox-output"
    run(SCRIPTS / "resolve-inbox.sh", cwd=inbox,
        env=os.environ | {"RESULT": path, "GITHUB_OUTPUT": str(output)})
    return output.read_text(encoding="utf-8").strip().removeprefix("commit=")


def dry_run(work, manifest, files):
    inbox, state, path = stage_inbox(work)
    git = ["git", "-C", inbox]
    if state == "created":
        run(*git, "add", "--", path)
        run(*git, "-c", "user.name=Linux package dry run", "-c", "user.email=dry-run@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", f"publish: add {path}")
        # The pinned validator gives the remote-tracking ref precedence.
        run(*git, "update-ref", "refs/remotes/origin/release-manifests", "HEAD")
    commit = inbox_commit(work, inbox, path)
    run(*git, "checkout", "--quiet", "--detach", commit)
    publisher = work / "publisher"
    publication_command(work, "validate-queue", inbox, commit, path, publisher / "config/products.json")
    publication_command(work, "stage", inbox / path, files, work / "stage", publisher / "pubkey.gpg")
    rendered = work / "aur"
    publication_command(work, "render-aur", inbox / path, rendered, "--artifacts", files)
    package = manifest["publish"]["aur"]["package"]
    version = manifest["version"]
    archive = next(item["filename"] for item in manifest["artifacts"]
                   if item["format"] == "tar.gz" and item["arch"] == "amd64")
    shutil.copyfile(files / archive, rendered / f"{package}-{version}-x86_64.tar.gz")
    run(SCRIPTS / "check-aur-release.sh", rendered, package, version, manifest["package"]["binary"], report=True)
    print("Dry run passed. Submission still checks the credential, the public release URLs, "
          "and whether the publisher is available.")


def submit(work):
    inbox, state, path = stage_inbox(work)
    if state == "created":
        run(SCRIPTS / "commit-release.sh", cwd=inbox, env=os.environ | {"RESULT": path})
    commit = inbox_commit(work, inbox, path)
    run(SCRIPTS / "dispatch-release.sh", cwd=work,
        env=os.environ | {"INBOX_COMMIT": commit, "MANIFEST_PATH": path})
    print(f"Requested publication of {path} at {commit}.")


def prepare():
    mode = os.environ["DRY_RUN"]
    if mode not in ("true", "false"):
        raise ReleaseError("dry-run must be the text true or false.")
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        raise ReleaseError("submit-linux-packages requires an x86-64 Linux runner (ubuntu-latest).")
    if mode == "false":
        missing = [name for name in APP_ENV if not os.environ.get(name)]
        if missing:
            raise ReleaseError(f"Missing publisher credential environment variables: {', '.join(missing)}.")
    # Only the token step uses them. Nothing this script starts should see them.
    for name in APP_ENV:
        os.environ.pop(name, None)
    if shutil.which("rpm") is None:
        run("sudo", "apt-get", "update")
        run("sudo", "apt-get", "install", "--yes", "rpm")
    workspace = Path(os.environ["GITHUB_WORKSPACE"])
    files = (workspace / os.environ["FILES_DIRECTORY"]).resolve()
    consumer = json.loads(os.environ["CONSUMER_PATH"])
    work = Path(tempfile.mkdtemp(prefix="repo-wyrd-foo-", dir=os.environ["RUNNER_TEMP"]))
    handoff = False
    try:
        checkout_publisher(work / "publisher")
        allowlist = json.loads((work / "publisher/config/products.json").read_text(encoding="utf-8"))
        manifest = build_manifest(
            os.environ["GITHUB_REPOSITORY"], run("git", "-C", workspace, "rev-parse", "HEAD"),
            os.environ["VERSION"], os.environ["RELEASE"], files, consumer, allowlist,
        )
        path = work / "manifest.json"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        if mode == "true":
            dry_run(work, manifest, files)
        else:
            publication_command(work, "validate", path)
            with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
                print(f"work={work}", file=output)
            handoff = True
    finally:
        if not handoff:
            shutil.rmtree(work)


def main():
    try:
        if sys.argv[1] == "prepare":
            prepare()
        elif sys.argv[1] == "submit":
            work = Path(os.environ["PUBLISHER_WORK"])
            try:
                submit(work)
            finally:
                shutil.rmtree(work)
        else:
            raise ReleaseError("Expected prepare or submit.")
    except (ValueError, KeyError, OSError, tarfile.TarError) as error:
        message = str(error).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print(f"::error::{message}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
