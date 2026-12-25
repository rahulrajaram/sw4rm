"""Release tags, notes and workflows, tried against throwaway repositories."""
from pathlib import Path
import re
import shutil
import subprocess
import sys
import zipfile

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import check_python_artifact  # noqa: E402
import release  # noqa: E402
import release_all  # noqa: E402
import release_notes  # noqa: E402
from installed_package_test import SDKS, TestFailure as PackageFailure, first_example, rust_manifest  # noqa: E402
from release_contract import CARRIERS, RELEASE_TAGS, bump, tag_errors  # noqa: E402

WORKFLOWS = ROOT / ".github/workflows"
VERSION = "7.8.9"


def git(root, *arguments):
    return subprocess.run(["git", *arguments], cwd=root, check=True, text=True,
                          capture_output=True).stdout.strip()


def commit(root, message):
    git(root, "add", "-A")
    git(root, "commit", "-qm", message)


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    """A clone at VERSION whose origin is a local bare repository."""
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(name, raising=False)
    origin, root = tmp_path / "origin.git", tmp_path / "checkout"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", origin], check=True)
    subprocess.run(["git", "init", "-q", "-b", "master", root], check=True)
    for key, value in {"user.name": "Test", "user.email": "test@example.invalid",
                       "core.hooksPath": "/dev/null", "commit.gpgsign": "false",
                       "tag.gpgsign": "false"}.items():
        git(root, "config", key, value)
    git(root, "remote", "add", "origin", str(origin))
    for path in {carrier.path for carrier in CARRIERS}:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / path, root / path)
    bump(root, VERSION)
    commit(root, "Initial")
    git(root, "push", "-q", "origin", "master")
    return root


def remote_tags(root):
    return re.findall(r"refs/tags/(\S+)", git(root, "ls-remote", "--tags", "origin"))


@pytest.fixture
def runs(monkeypatch):
    """Answer for GitHub: record the tags on origin when each workflow is read."""
    seen, results = [], {}

    def latest_run(root, workflow, tag):
        seen.append((workflow, sorted(remote_tags(root))))
        return {"status": "completed", "conclusion": results.get(tag, "success"), "url": "run-url"}
    monkeypatch.setattr(release_all, "latest_run", latest_run)
    monkeypatch.setattr(release_all.subprocess, "run", _with_gh(subprocess.run))
    return seen, results


def _with_gh(real):
    def fake(command, *args, **kwargs):
        if command[0] == "gh":
            return subprocess.CompletedProcess(command, 0)
        return real(command, *args, **kwargs)
    return fake


def test_each_tag_waits_for_the_workflow_of_the_one_before(checkout, runs):
    seen, _ = runs
    release_all.release_all(checkout, VERSION, True, 5, 0)
    assert list(release_all.WORKFLOWS) == list(RELEASE_TAGS)
    pushed = [f"{sdk}-v{VERSION}" for sdk in RELEASE_TAGS]
    assert [tags for _, tags in seen] == [sorted(pushed[:count]) for count in range(1, 6)]


def test_a_failed_workflow_stops_the_release_and_a_rerun_continues(checkout, runs):
    _, results = runs
    results[f"npm-v{VERSION}"] = "failure"
    with pytest.raises(release.ReleaseError, match="npm.*failure"):
        release_all.release_all(checkout, VERSION, True, 5, 0)
    assert sorted(remote_tags(checkout)) == [f"npm-v{VERSION}", f"py-v{VERSION}"]
    results.clear()  # The owner reran the workflow.
    release_all.release_all(checkout, VERSION, True, 5, 0)
    assert len(remote_tags(checkout)) == 5


def test_without_push_no_tag_is_created(checkout, runs):
    release_all.release_all(checkout, VERSION, False, 5, 0)
    assert git(checkout, "tag") == "" and remote_tags(checkout) == []


def test_a_workflow_that_never_ends_stops_the_release(checkout, runs, monkeypatch):
    monkeypatch.setattr(release_all, "latest_run", lambda *_: None)
    with pytest.raises(release.ReleaseError, match="no run found"):
        release_all.release_all(checkout, VERSION, True, 0, 0)
    assert remote_tags(checkout) == [f"py-v{VERSION}"]


def _dirty(root):
    (root / "stray.txt").write_text("x")


def _unpushed(root):
    git(root, "commit", "-q", "--allow-empty", "-m", "Local")


def _mixed_versions(root):
    path = root / "sdks/js_sdk/package.json"
    path.write_text(path.read_text().replace(VERSION, "1.1.1", 1))
    commit(root, "Drift")
    git(root, "push", "-q", "origin", "master")


def _moved_tag(root):
    git(root, "tag", f"ex-v{VERSION}")
    git(root, "push", "-q", "origin", f"ex-v{VERSION}")
    git(root, "tag", "-d", f"ex-v{VERSION}")
    git(root, "commit", "-q", "--allow-empty", "-m", "Later")
    git(root, "push", "-q", "origin", "master")


@pytest.mark.parametrize("spoil, reason", [
    (_dirty, "uncommitted"), (_unpushed, "not the tip"), (_mixed_versions, "package.json"),
    (_moved_tag, f"ex-v{VERSION} already names another commit")])
def test_an_unsafe_release_creates_no_tag(checkout, runs, spoil, reason):
    spoil(checkout)
    before = remote_tags(checkout)
    with pytest.raises(release.ReleaseError, match=reason):
        release_all.release_all(checkout, VERSION, True, 5, 0)
    assert git(checkout, "tag") == "" and remote_tags(checkout) == before


def test_a_tag_must_name_the_version_of_the_checkout(checkout):
    assert tag_errors(checkout, f"py-v{VERSION}") == tag_errors(checkout, f"py-test-v{VERSION}") == ()
    assert tag_errors(checkout, "py-v7.8.8") and tag_errors(checkout, f"go-v{VERSION}")


def test_notes_list_only_that_sdk_since_its_previous_version(checkout):
    def change(path, message):
        (checkout / path).parent.mkdir(parents=True, exist_ok=True)
        (checkout / path).write_text(message)
        commit(checkout, message)
    change("sdks/py_sdk/a.py", "fix: Old change")
    for tag in ("py-v0.9.0", "py-v0.10.0", "npm-v0.11.0"):
        git(checkout, "tag", tag)
    change("sdks/py_sdk/a.py", "feat: New Python call")
    change("sdks/js_sdk/a.ts", "fix: JavaScript only")
    change("protos/a.proto", "docs: Shared contract")
    git(checkout, "tag", "py-v0.11.0")
    text = release_notes.notes(checkout, "py-v0.11.0")
    assert "Changes since py-v0.10.0" in text
    assert "- feat: New Python call" in text and "- docs: Shared contract" in text
    assert "Old change" not in text and "JavaScript only" not in text


def workflow(path):
    document = yaml.safe_load(path.read_text())
    assert isinstance(document, dict) and document["jobs"], path
    return document


@pytest.mark.parametrize("path", sorted(WORKFLOWS.glob("*.yml")), ids=lambda path: path.name)
def test_every_workflow_is_valid_yaml(path):
    workflow(path)


PUBLISHING = {name: workflow(WORKFLOWS / name) for name in
              sorted({*release_all.WORKFLOWS.values(), "release-python-test.yml"})}


@pytest.mark.parametrize("name", [*PUBLISHING, "verify-sdk.yml"])
def test_actions_that_can_affect_a_release_are_pinned_to_a_commit(name):
    used = [step["uses"] for job in workflow(WORKFLOWS / name)["jobs"].values()
            for step in job.get("steps", ()) if "uses" in step]
    assert used and [action for action in used if not re.search(r"@[0-9a-f]{40}$", action)] == []


@pytest.mark.parametrize("name", PUBLISHING)
def test_nothing_is_published_before_the_sdk_is_verified(name):
    jobs = PUBLISHING[name]["jobs"]
    verified = {key for key, job in jobs.items() if job.get("uses") == "./.github/workflows/verify-sdk.yml"
                and job["with"]["tests"] is True}
    publishing = [job for key, job in jobs.items() if key not in verified]
    assert verified and publishing
    for job in publishing:
        assert job["needs"] in verified
        assert any("release_contract.py --tag" in step.get("run", "") for step in job["steps"])


def test_the_verification_tests_every_sdk_and_its_package():
    steps = workflow(WORKFLOWS / "verify-sdk.yml")["jobs"]["verify"]["steps"]
    script = "\n".join(step.get("run", "") for step in steps)
    for sdk in RELEASE_TAGS:
        assert re.search(rf"^\s*{sdk}\) make test-", script, re.MULTILINE), sdk
    assert "installed_package_test.py" in script
    matrix = workflow(WORKFLOWS / "ci-installed-packages.yml")["jobs"]["installed-package"]["strategy"]["matrix"]
    assert set(matrix["sdk"]) == set(RELEASE_TAGS)


def test_the_package_test_takes_the_example_and_dependencies_from_the_readme():
    readme = ('```rust\nskipped\n```\n## Quick Start\n```toml\n[dependencies]\nsw4rm-sdk = "1"\ntokio = "1"\n```\n'
              '```rust\nfirst\n```\n```rust\nsecond\n```\n')
    assert first_example(readme, ("rust",)) == "first\n"
    assert first_example(readme + "<!-- first-example -->\n```rust\nmarked\n```\n", ("rust",)) == "marked\n"
    manifest = rust_manifest(readme, Path("/crate"))
    assert 'sw4rm-sdk = { path = "/crate" }' in manifest and 'tokio = "1"' in manifest
    with pytest.raises(PackageFailure):
        first_example("# No example", ("rust",))


@pytest.mark.parametrize("sdk", SDKS)
def test_each_readme_has_a_first_example(sdk):
    readme = (ROOT / "sdks" / SDKS[sdk].directory / "README.md").read_text()
    assert "agent" in first_example(readme, SDKS[sdk].languages)


def test_the_secret_scan_does_not_claim_a_pass_without_a_scanner(checkout, monkeypatch, capsys):
    import check_secrets
    (checkout / "key.py").write_text("token = 1")
    git(checkout, "add", "key.py")
    monkeypatch.chdir(checkout)
    monkeypatch.setattr(check_secrets.shutil, "which", lambda _: None)
    check_secrets.check_secrets()
    output = capsys.readouterr().out
    assert "NOT SCANNED" in output and "passed" not in output


@pytest.mark.parametrize("path", ("README.md", "docker/docker-compose.yml"))
def test_the_service_images_carry_the_version_of_the_checkout(path):
    text = (ROOT / "sdks/py_sdk/reference-services" / path).read_text()
    tags = re.findall(r'(?:reference-(?:\$service|registry|router|scheduler)"?:|image\.tag=)(\d[\d.]*\d)', text)
    current = CARRIERS[1].read((ROOT / CARRIERS[1].path).read_text())
    assert tags and set(tags) == {current}


def test_a_wheel_with_bindings_of_a_newer_generator_is_refused(tmp_path):
    wheel = tmp_path / "sw4rm_sdk-0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for name in ("clients/router.py", "protos/router_pb2.py", "clients/protocol.py",
                     "clients/protocol_methods.py"):
            archive.writestr(f"sw4rm/{name}", "")
        archive.writestr("sw4rm_policies/quorum.py", "")
        archive.writestr("sw4rm/protos/router_pb2_grpc.py", "GRPC_GENERATED_VERSION = '1.76.0'")
    with pytest.raises(ValueError, match="Python 3.12 or older"):
        check_python_artifact.check(wheel)
