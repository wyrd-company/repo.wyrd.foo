# ---
# relationships:
#   verifies: package-repository-publishing
# ---

import copy
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/submit-linux-packages.py"
SPEC = importlib.util.spec_from_file_location("submit_linux_packages", SCRIPT)
action = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(action)
ACTION = (ROOT / ".github/actions/submit-linux-packages/action.yml").read_text(encoding="utf-8")
FIXTURE = ROOT / "tests/fixtures/sample-tool-1.2.3.json"
GIT = "/usr/bin/git"
MANIFEST_PATH = "releases/sample-tool/1.2.3.json"
PUBLISHER_SENTINEL = "PUBLISHER_CODE_SHA_SENTINEL"


def consumer_path():
    return {
        "packages": ["sample-tool"],
        "architectures": ["amd64", "arm64"],
        "apt": {
            "url": "https://repo.wyrd.foo/apt",
            "key": "https://repo.wyrd.foo/pubkey.asc",
            "suite": "stable",
            "component": "main",
        },
        "rpm": {"repository_file": "https://repo.wyrd.foo/wyrd.repo"},
        "aur": {"packages": ["sample-tool-bin"]},
    }


def step(name):
    """The named step of the action, with the YAML's indentation removed."""
    _, _, body = ACTION.partition(f"    - name: {name}\n")
    assert body, name
    return [line.strip() for line in body.partition("\n    - name: ")[0].strip().splitlines()]


class ActionTests(unittest.TestCase):
    TOKEN_STEP = "Create repository-scoped installation token"
    SUBMIT_STEP = "Commit release manifest and request publication"

    def test_a_dry_run_reaches_no_step_that_takes_a_credential(self):
        for name in (self.TOKEN_STEP, self.SUBMIT_STEP):
            with self.subTest(name=name):
                self.assertIn("if: inputs.dry-run == 'false'", step(name))
        self.assertEqual(ACTION.count("    - name: "), 3)

    def test_the_token_is_limited_to_the_publisher_contents(self):
        lines = step(self.TOKEN_STEP)
        self.assertEqual(lines[lines.index("with:") + 1:], [
            "client-id: ${{ env.REPO_WYRD_FOO_PUBLISHER_APP_ID }}",
            "private-key: ${{ env.REPO_WYRD_FOO_PUBLISHER_PRIVATE_KEY }}",
            "owner: wyrd-company",
            "repositories: repo.wyrd.foo",
            "permission-contents: write",
        ])

    def test_each_step_receives_its_inputs_and_only_the_token_step_the_key(self):
        prepare = step("Prepare Linux package submission")
        for line in ("VERSION: ${{ inputs.version }}", "RELEASE: ${{ inputs.release }}",
                     "FILES_DIRECTORY: ${{ inputs.files-directory }}",
                     "CONSUMER_PATH: ${{ inputs.consumer-path }}", "DRY_RUN: ${{ inputs.dry-run }}"):
            with self.subTest(line=line):
                self.assertIn(line, prepare)
        submit = step(self.SUBMIT_STEP)
        for line in ("APP_SLUG: ${{ steps.token.outputs.app-slug }}", "APP_TOKEN: ${{ steps.token.outputs.token }}",
                     "GH_TOKEN: ${{ steps.token.outputs.token }}",
                     "PUBLISHER_WORK: ${{ steps.prepare.outputs.work }}",
                     *(f'{name}: ""' for name in action.APP_ENV)):
            with self.subTest(line=line):
                self.assertIn(line, submit)


class InputTests(unittest.TestCase):
    def test_requires_one_valid_live_workflow_pin(self):
        pin = "a" * 40
        line = f"    ref: {pin} # {PUBLISHER_SENTINEL}"
        self.assertEqual(action.publisher_pin(f"    ref: other\n{line}"), pin)
        for workflow in ("", f"{line}\n{line}", line.replace(pin, pin[:-1]), line.replace(pin, "main")):
            with self.subTest(workflow=workflow):
                with self.assertRaisesRegex(action.ReleaseError, "one ref with a 40-hex commit"):
                    action.publisher_pin(workflow)

    def test_requires_one_allowlist_entry_for_calling_repository(self):
        source = {"source_repository": "wyrd-company/sample-tool"}
        unrelated = {"source_repository": "wyrd-company/unrelated"}
        self.assertEqual(action.select_product({"tool": source, "unrelated": unrelated},
                                               source["source_repository"]), ("tool", source))
        for products in ({"unrelated": unrelated}, {"tool": source, "other": source}):
            with self.subTest(products=products):
                with self.assertRaisesRegex(action.ReleaseError, source["source_repository"]):
                    action.select_product(products, source["source_repository"])

    def test_consumer_path_matches_every_published_setting(self):
        product = json.loads(FIXTURE.read_text())
        expected = consumer_path()
        action.check_consumer_path(expected, product)
        alternate = copy.deepcopy(expected)
        alternate["apt"]["key"] = "https://repo.wyrd.foo/pubkey.gpg"
        alternate["architectures"].reverse()
        action.check_consumer_path(alternate, product)
        for group, key, wrong in (
            ("", "packages", ["unrelated", "sample-tool"]),
            ("", "architectures", ["amd64"]),
            ("apt", "url", "https://elsewhere.example/apt"),
            ("apt", "suite", "devel"),
            ("apt", "component", "extra"),
            ("apt", "key", "https://repo.wyrd.foo/wrong.asc"),
            ("rpm", "repository_file", "https://elsewhere.example/wyrd.repo"),
            ("aur", "packages", ["unrelated"]),
        ):
            with self.subTest(group=group, key=key):
                given = copy.deepcopy(expected)
                (given[group] if group else given)[key] = wrong
                with self.assertRaisesRegex(action.ReleaseError, "consumer-path expected .*; got"):
                    action.check_consumer_path(given, product)
        for value in ({}, expected | {"unknown": True}, expected | {"apt": expected["apt"] | {"unknown": True}},
                      {key: value for key, value in expected.items() if key != "aur"}):
            with self.subTest(value=value):
                with self.assertRaisesRegex(action.ReleaseError, "consumer-path expected .*; got"):
                    action.check_consumer_path(value, product)

    def test_only_accepts_the_two_literal_modes(self):
        for value in ("", "True", "FALSE", "yes", "true "):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"DRY_RUN": value}, clear=True):
                with self.assertRaisesRegex(action.ReleaseError, "text true or false"):
                    action.prepare()

    def test_only_supports_x86_64_linux(self):
        for system, machine in (("Linux", "arm64"), ("Darwin", "x86_64")):
            with self.subTest(system=system, machine=machine), mock.patch.dict(os.environ, {"DRY_RUN": "true"}):
                with mock.patch.object(action.platform, "system", return_value=system):
                    with mock.patch.object(action.platform, "machine", return_value=machine):
                        with self.assertRaisesRegex(action.ReleaseError, "requires an x86-64 Linux runner"):
                            action.prepare()

    def test_real_submission_names_each_missing_credential(self):
        for missing in action.APP_ENV:
            environment = {"DRY_RUN": "false"} | {name: "fixture" for name in action.APP_ENV if name != missing}
            with self.subTest(missing=missing), mock.patch.dict(os.environ, environment, clear=True):
                with self.assertRaisesRegex(action.ReleaseError, f"variables: {missing}"):
                    action.prepare()


@unittest.skipUnless(Path(GIT).exists(), "system git is required")
class SubmissionTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.source = self.root / "source"
        self.publisher = self.root / "publisher"
        self.files = self.source / "release files"
        self.tools = self.root / "bin"
        self.tools.mkdir()
        self.output = self.root / "outputs"
        self.aur = self.root / "aur.log"
        self.dispatches = self.root / "dispatches"
        self.gitconfig = self.root / "gitconfig"
        self.environment = os.environ | {
            "PATH": f"{self.tools}:{os.environ['PATH']}",
            "GIT_CONFIG_GLOBAL": str(self.gitconfig),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GITHUB_WORKSPACE": str(self.source),
            "GITHUB_REPOSITORY": "wyrd-company/sample-tool",
            "CONSUMER_PATH": json.dumps(consumer_path()),
            "GITHUB_OUTPUT": str(self.output),
            "RUNNER_TEMP": str(self.root),
            "FILES_DIRECTORY": "release files",
            "VERSION": "1.2.3",
            "RELEASE": "1.2.3",
            "DRY_RUN": "true",
            "AUR_LOG": str(self.aur),
            "DISPATCH_LOG": str(self.dispatches),
        }
        for secret in (*action.APP_ENV, "APP_TOKEN", "GH_TOKEN"):
            self.environment.pop(secret, None)
        environment = mock.patch.dict(os.environ, self.environment, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.git(self.root, "config", "--global", "user.name", "Package Test")
        self.git(self.root, "config", "--global", "user.email", "test@example.invalid")
        self.git(self.root, "config", "--global", "commit.gpgsign", "false")
        self.git(self.root, "init", "--quiet", "--initial-branch=main", str(self.source))
        self.git(self.source, "commit", "--quiet", "--allow-empty", "-m", "release")
        self.git(self.source, "tag", "-a", "1.2.3", "-m", "version")
        self.git(self.root, "init", "--quiet", "--initial-branch=main", str(self.publisher))
        self.git(self.publisher, "commit", "--quiet", "--allow-empty", "-m", "empty inbox")
        self.inbox_origin = self.git(self.publisher, "rev-parse", "HEAD")
        self.git(self.publisher, "branch", "release-manifests")
        allowlist_file = self.publisher / "config/products.json"
        allowlist_file.parent.mkdir()
        fixture = json.loads(FIXTURE.read_text())
        self.allowlist = {
            "schema_version": 1,
            "x-relationships": {"implements": ["package-repository-publishing"]},
            "products": {"sample-tool": {
                "source_repository": fixture["source"]["repository"],
                "package": fixture["package"],
                "publish": fixture["publish"],
            }},
        }
        allowlist_file.write_text(json.dumps(self.allowlist))
        (self.publisher / "scripts").mkdir()
        shutil.copy(ROOT / "scripts/repository.py", self.publisher / "scripts/repository.py")
        shutil.copy(ROOT / "pubkey.gpg", self.publisher / "pubkey.gpg")
        self.git(self.publisher, "add", ".")
        self.git(self.publisher, "commit", "--quiet", "-m", "pinned publisher")
        self.pin = self.git(self.publisher, "rev-parse", "HEAD")
        workflow = self.publisher / ".github/workflows/publish.yml"
        workflow.parent.mkdir(parents=True)
        workflow.write_text(f"          ref: {self.pin} # {PUBLISHER_SENTINEL}\n")
        # Using main's files instead of the pin must fail.
        allowlist_file.write_text("{}")
        (self.publisher / "scripts/repository.py").write_text("raise RuntimeError('use the pin')\n")
        self.git(self.publisher, "add", ".")
        self.git(self.publisher, "commit", "--quiet", "-m", "new workflow pins previous publisher")
        for url, path in ((action.PUBLISHER_URL, self.publisher),
                          ("https://github.com/wyrd-company/sample-tool.git", self.source)):
            self.git(self.root, "config", "--global", f"url.{path.as_uri()}.insteadOf", url)

        (self.tools / "git").symlink_to(GIT)
        for package_tool in ("dpkg-deb", "rpm"):
            self.executable(self.tools / package_tool, """
                import os
                import sys
                from pathlib import Path
                assert not any(name.startswith("REPO_WYRD_FOO_PUBLISHER_") for name in os.environ)
                arguments = sys.argv[1:]
                if arguments[:1] == ["-f"]:
                    name, version, architecture = Path(arguments[1]).read_text().splitlines()
                    print({"Package": name, "Version": version, "Architecture": architecture}[arguments[2]])
                else:
                    name, version, architecture = Path(arguments[-1]).read_text().splitlines()
                    print(name)
                    if "%{VERSION}" in arguments[2]:
                        print(version)
                    print(architecture)
            """)
        self.executable(self.tools / "gh", """
            import json
            import os
            import sys
            assert sys.argv[1:] == ["api", "--method", "POST",
                                   "repos/wyrd-company/repo.wyrd.foo/dispatches", "--input", "-"]
            assert os.environ["GH_TOKEN"] == "fake-token"
            with open(os.environ["DISPATCH_LOG"], "a") as output:
                print(json.dumps(json.load(sys.stdin)), file=output)
        """)
        run_scripts = self.root / "action-scripts"
        run_scripts.mkdir()
        self.script = run_scripts / SCRIPT.name
        for name in (SCRIPT.name, "resolve-inbox.sh", "commit-release.sh", "dispatch-release.sh"):
            shutil.copy2(ROOT / "scripts" / name, run_scripts / name)
        self.executable(run_scripts / "check-aur-release.sh", """
            import hashlib
            import os
            import sys
            from pathlib import Path
            rendered, package, version, binary = sys.argv[1:]
            assert (package, version, binary) == ("sample-tool-bin", "1.2.3", "sample-tool")
            archive = f"{package}-{version}-x86_64.tar.gz"
            recipe = (Path(rendered) / "PKGBUILD").read_text()
            assert "${pkgname}-${pkgver}-x86_64.tar.gz::https://repo.wyrd.foo/artifacts/" in recipe
            assert hashlib.sha256((Path(rendered) / archive).read_bytes()).hexdigest() in recipe
            Path(os.environ["AUR_LOG"]).write_text(recipe)
        """)
        self.files.mkdir()
        for name, machine in (("neutral-c.tar.gz", 62), ("neutral-b.tar.gz", 183)):
            self.archive(name, machine)
        self.archive("neutral-a.tar.gz", 62, elf=False)
        self.archive("nested.tar.gz", 62, binary="bin/sample-tool")
        self.archive("other-machine.tar.gz", 243)
        self.archive("other-type.tar.gz", 62, elf_type=1)
        self.archive("other-abi.tar.gz", 62, abi=9)
        for suffix, archs in (("deb", ("amd64", "arm64")), ("rpm", ("x86_64", "aarch64"))):
            for index, arch in enumerate(archs):
                (self.files / f"neutral-{index}.{suffix}").write_text(f"sample-tool\n1.2.3\n{arch}\n")
            (self.files / f"other.{suffix}").write_text(f"other-tool\n1.2.3\n{archs[0]}\n")
        self.write_checksums()

    def git(self, directory, *args):
        return subprocess.check_output([GIT, "-C", directory, *args], text=True).strip()

    def executable(self, path, code):
        import textwrap
        path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(code).lstrip())
        path.chmod(0o755)

    def archive(self, name, machine, *, elf=True, binary="sample-tool", elf_type=2, abi=0):
        header = b"\x7fELF\x02\x01\x01" + bytes([abi]) + bytes(8)
        header += elf_type.to_bytes(2, "little") + machine.to_bytes(2, "little")
        if not elf:
            # Keep the type and architecture offsets so the magic itself is tested.
            header = b"\xcf\xfa\xed\xfe" + header[4:]
        with tarfile.open(self.files / name, "w:gz") as tar:
            for member, contents in ((binary, header),
                                     ("LICENSE", b"test"), ("README.md", b"test")):
                info = tarfile.TarInfo(member)
                info.size = len(contents)
                tar.addfile(info, io.BytesIO(contents))

    def write_checksums(self, exclude=()):
        rows = [
            f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n"
            for path in sorted(self.files.iterdir()) if path.name not in ("SHA256SUMS", *exclude)
        ]
        (self.files / "SHA256SUMS").write_text("".join(rows))

    def invoke(self, command="prepare", **env):
        return subprocess.run(
            [sys.executable, self.script, command], text=True, capture_output=True,
            env=self.environment | env,
        )

    def check_failure(self, result, reason):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count("::error::"), 1, result.stdout)
        self.assertIn(reason, result.stdout)
        self.assertEqual(result.stderr, "")

    def submit(self):
        credentials = dict.fromkeys(action.APP_ENV, "fixture")
        result = self.invoke(DRY_RUN="false", **credentials)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        work = self.output.read_text().splitlines()[-1].removeprefix("work=")
        result = self.invoke("submit", PUBLISHER_WORK=work, APP_SLUG="test-publisher",
                             APP_TOKEN="fake-token", GH_TOKEN="fake-token")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("fake-token", result.stdout + result.stderr)

    def test_dry_run_uses_live_pin_and_inbox_without_disclosing_or_dispatching(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(self.pin, result.stdout)
        for deferred in ("credential", "public release URLs", "publisher is available"):
            self.assertIn(deferred, result.stdout)
        self.assertTrue(self.aur.is_file())
        self.assertFalse(self.dispatches.exists())
        self.assertEqual(self.git(self.publisher, "rev-parse", "release-manifests"), self.inbox_origin)
        self.assertFalse(self.output.exists())

    def test_real_retries_dispatch_original_addition_and_dry_run_validates_it(self):
        self.submit()
        addition = self.git(self.publisher, "rev-parse", "release-manifests")
        content = self.git(self.publisher, "show", f"{addition}:{MANIFEST_PATH}")
        manifest = json.loads(content)
        self.assertEqual(manifest["source"]["commit"], self.git(self.source, "rev-parse", "HEAD"))
        self.assertEqual([item["filename"] for item in manifest["artifacts"]], [
            "neutral-c.tar.gz", "neutral-b.tar.gz", "neutral-0.deb",
            "neutral-1.deb", "neutral-0.rpm", "neutral-1.rpm",
        ])
        checkout = self.root / "inbox-updater"
        self.git(self.root, "clone", "--quiet", "--branch", "release-manifests", str(self.publisher), str(checkout))
        self.git(checkout, "commit", "--quiet", "--allow-empty", "-m", "later inbox commit")
        self.git(checkout, "push", "--quiet", "origin", "HEAD:release-manifests")
        tip = self.git(self.publisher, "rev-parse", "release-manifests")
        self.submit()
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git(self.publisher, "rev-parse", "release-manifests"), tip)
        self.assertEqual([json.loads(line) for line in self.dispatches.read_text().splitlines()], [{
            "event_type": "release-manifest",
            "client_payload": {"commit": addition, "path": MANIFEST_PATH},
        }] * 2)

    def test_rejects_a_different_tag_and_a_tag_at_another_commit(self):
        self.check_failure(self.invoke(RELEASE="v1.2.3"), "version and tag must be the same")
        self.git(self.source, "commit", "--quiet", "--allow-empty", "-m", "untagged commit")
        self.check_failure(self.invoke(), "source tag does not resolve to source.commit")

    def test_dry_run_rejects_a_consumer_path_without_the_aur_package(self):
        consumer = consumer_path()
        del consumer["aur"]
        self.check_failure(self.invoke(CONSUMER_PATH=json.dumps(consumer)), "consumer-path expected")
        self.assertFalse(self.aur.exists())

    def test_rejects_inbox_version_already_used_by_different_content(self):
        self.submit()
        self.archive("neutral-c.tar.gz", 62, abi=3)
        self.write_checksums()
        self.check_failure(self.invoke(), "immutable release manifest already exists with different content")

    def test_publisher_stage_checks_the_package_metadata(self):
        (self.files / "neutral-0.deb").write_text("sample-tool\n9.8.7\namd64\n")
        self.write_checksums()
        self.check_failure(self.invoke(), "DEB metadata disagrees with manifest: neutral-0.deb")
        self.assertFalse(self.aur.exists())

    def test_reports_missing_and_duplicate_matches(self):
        path = self.files / "neutral-0.rpm"
        duplicate = self.files / "duplicate.rpm"
        shutil.copyfile(path, duplicate)
        self.write_checksums()
        result = self.invoke()
        self.check_failure(result, "Expected one rpm amd64")
        self.assertIn("found ['duplicate.rpm', 'neutral-0.rpm']", result.stdout)
        duplicate.unlink()
        path.unlink()
        self.write_checksums()
        result = self.invoke()
        self.check_failure(result, "Expected one rpm amd64")
        self.assertIn("Inspected ['neutral-1.rpm', 'other.rpm']", result.stdout)

    def test_each_selected_file_requires_one_matching_checksum(self):
        path = self.files / "neutral-1.rpm"
        self.write_checksums(exclude=(path.name,))
        self.check_failure(self.invoke(), f"{path.name} must match")
        self.write_checksums()
        with (self.files / "SHA256SUMS").open("a") as output:
            print(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}", file=output)
        self.check_failure(self.invoke(), f"{path.name} must match")
        self.write_checksums()
        path.write_text("sample-tool\n1.2.3\naarch64")
        self.check_failure(self.invoke(), f"{path.name} must match")


class AurTests(unittest.TestCase):
    def simulate(self, scenario):
        import textwrap

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "docker.log"
            docker = root / "docker"
            docker.write_text(f"#!{sys.executable}\n" + textwrap.dedent(r"""
                import json
                import os
                import sys
                from pathlib import Path

                args = sys.argv[1:]
                log = Path(os.environ["DOCKER_LOG"])
                previous = log.read_text().splitlines() if log.exists() else []
                with log.open("a") as output:
                    print(json.dumps(args), file=output)
                scenario = os.environ["AUR_SCENARIO"]
                case, *arguments = args
                if case == "build":
                    print("arch-image")
                elif case == "run":
                    assert "--privileged" in arguments and arguments[-1] == "/sbin/init"
                    count = sum(json.loads(line)[0] == "run" for line in previous)
                    print(f"system-{count + 1}")
                elif case == "exec":
                    user = None
                    environment = {}
                    while arguments[0].startswith("--"):
                        option, value, *arguments = arguments
                        if option == "--env":
                            environment.update([value.split("=", 1)])
                        if option == "--user":
                            user = value
                    container, program, *rest = arguments
                    if program == "systemctl":
                        print("starting" if scenario == "never-boots" else "degraded")
                    elif program == "git" and "clone" in rest:
                        assert user == "builder"
                        assert "https://aur.archlinux.org/sample-tool-bin.git" in rest
                        if scenario == "unreadable":
                            sys.exit("AUR unreachable")
                    elif program == "git" and "rev-parse" in rest:
                        if scenario in ("empty", "wrong-version-unpublished"):
                            sys.exit(1)
                    elif program == "cat":
                        print("pkgver = 1.2.2\npkgrel = 1")
                    elif program == "vercmp":
                        assert rest == ["1.2.2-1", "1.2.3-1"]
                        if scenario == "comparison-error":
                            sys.exit("vercmp failed")
                        print("1" if scenario == "newer" else "-1")
                    elif program == "makepkg":
                        assert user == "builder"
                        assert "--skipinteg" not in rest and "--skipchecksums" not in rest
                        if rest == ["--packagelist"]:
                            print("/home/builder/candidate/sample-tool-bin-1.2.3-1-x86_64.pkg.tar.zst")
                        elif "--verifysource" in rest:
                            if scenario == "old-unreachable":
                                sys.exit("curl: (7) Failed to connect to repo.wyrd.foo")
                            if scenario in ("old-503", "old-429"):
                                sys.exit(f"curl: (22) The requested URL returned error: {scenario[4:]}")
                            if scenario == "old-gone":
                                sys.exit("curl: (22) The requested URL returned error: 404")
                            if scenario == "old-altered":
                                sys.exit("One or more files did not pass the validity check!")
                        elif "--install" in rest and scenario in ("old-gone", "old-altered"):
                            sys.exit(f"makepkg: {scenario}")
                        elif "--install" in rest and scenario == "old-fails":
                            sys.exit("pacman: published files conflict")
                        elif "--install" in rest and scenario == "old-build-fails":
                            sys.exit("makepkg: published build failed")
                        elif "--install" not in rest and scenario == "candidate-fails":
                            sys.exit("AUR source failed SHA-256")
                    elif program == "pacman" and rest[0] == "-U":
                        assert not rest[-1].startswith("/tmp/")
                        assert environment == {"LC_ALL": "C.UTF-8"}
                        if (scenario, container) in (("install-fails", "system-1"), ("upgrade-fails", "system-2")):
                            print("sample-tool-bin: /usr/bin/sample-tool exists in filesystem")
                            sys.exit("error: failed to commit transaction")
                        if (scenario, container) in (("install-script-fails", "system-1"), ("upgrade-script-fails", "system-2")):
                            # Docker can put a script's output in the middle of pacman's message.
                            print("error: adduser: command not found\ncommand failed to execute correctly")
                        if scenario == "install-script-killed":
                            print("error: command terminated by signal 9: Killed", file=sys.stderr)
                    elif program == "pacman" and rest[0] == "-Qp":
                        print("sample-tool-bin 1.2.3-1")
                    elif program == "pacman" and rest[0] == "-Q":
                        if scenario.startswith("wrong-version") or (scenario, container) == ("wrong-upgrade", "system-2"):
                            print("sample-tool-bin 1.2.4-1")
                        elif container == "system-2" and not any(
                            "system-2" in call and "-U" in call
                            for call in map(json.loads, previous)
                        ):
                            print("sample-tool-bin 1.2.2-1")
                        else:
                            print("sample-tool-bin 1.2.3-1")
                    elif program == "pacman" and rest[0] == "-Qqo":
                        assert rest[-1] == "/usr/bin/sample-tool"
                        print("other-package" if scenario == "wrong-owner" else "sample-tool-bin")
            """).lstrip())
            docker.chmod(0o755)
            (root / "sleep").symlink_to("/bin/true")
            result = subprocess.run(
                [ROOT / "scripts/check-aur-release.sh", root, "sample-tool-bin", "1.2.3", "sample-tool"],
                capture_output=True, text=True,
                env=os.environ | {
                    "PATH": f"{root}:{os.environ['PATH']}",
                    "AUR_SCENARIO": scenario,
                    "DOCKER_LOG": str(log),
                },
            )
            return result, [json.loads(line) for line in log.read_text().splitlines()]

    def test_builds_as_builder_and_upgrades_on_second_system(self):
        result, calls = self.simulate("older")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Installed candidate sample-tool-bin 1.2.3-1 over published sample-tool-bin 1.2.2-1",
                      result.stdout)
        self.assertEqual([call[1] for call in calls if call[0] == "rm"], ["-f", "-f"])
        self.assertEqual([call[2] for call in calls if call[0] == "rm"], ["system-1", "system-2"])

    def test_refuses_candidate_build_install_version_and_ownership_failures(self):
        for scenario, error in (
            ("candidate-fails", "AUR source failed SHA-256"),
            ("wrong-version", "expected sample-tool-bin at pkgver 1.2.3"),
            ("wrong-version-unpublished", "expected sample-tool-bin at pkgver 1.2.3"),
            ("wrong-upgrade", "expected sample-tool-bin at pkgver 1.2.3"),
            ("wrong-owner", "owned by other-package, expected sample-tool-bin"),
            ("never-boots", "did not finish booting systemd (starting)"),
            ("install-fails", "/usr/bin/sample-tool exists in filesystem"),
            ("upgrade-fails", "/usr/bin/sample-tool exists in filesystem"),
            ("install-script-fails", "An install script of sample-tool-bin 1.2.3 failed"),
            ("upgrade-script-fails", "An install script of sample-tool-bin 1.2.3 failed"),
            ("install-script-killed", "An install script of sample-tool-bin 1.2.3 failed"),
        ):
            with self.subTest(scenario=scenario):
                result, _ = self.simulate(scenario)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(error, result.stderr)

    def test_fails_if_aur_is_unreadable_or_newer(self):
        for scenario, error in (
            ("unreadable", "Cannot read AUR package sample-tool-bin after four attempts. AUR unreachable"),
            ("newer", "The AUR has newer sample-tool-bin"),
            ("comparison-error", "vercmp failed"),
            *((scenario, "Cannot download the published sample-tool-bin 1.2.2-1 after four attempts")
              for scenario in ("old-unreachable", "old-503", "old-429")),
        ):
            with self.subTest(scenario=scenario):
                result, calls = self.simulate(scenario)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(error, result.stderr)
                self.assertEqual(sum("clone" in call for call in calls), 4 if scenario == "unreadable" else 1)
                self.assertEqual(sum("--verifysource" in call for call in calls), 4 if scenario.startswith("old-") else 0)
                self.assertFalse(any("makepkg" in call and "--install" in call for call in calls))

    def test_empty_or_uninstallable_published_recipe_does_not_block_first_install(self):
        for scenario, message in (
            ("empty", "The AUR has no published sample-tool-bin to upgrade."),
            ("old-fails", "pacman: published files conflict"),
            ("old-build-fails", "makepkg: published build failed"),
            ("old-gone", "makepkg: old-gone"),
            ("old-altered", "makepkg: old-altered"),
        ):
            with self.subTest(scenario=scenario):
                result, calls = self.simulate(scenario)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("verified it owns /usr/bin/sample-tool", result.stdout)
                self.assertIn(message, result.stdout)
                installs = [call for call in calls if "pacman" in call and "-U" in call]
                self.assertEqual(len(installs), 1)
