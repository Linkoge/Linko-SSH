"""Tooling tests for scripts/linko_build.py: versioning, atomic delivery, health and rollback.

No Flutter, no Android SDK: the APK builder is injected and aapt2/apksigner are
stand-in scripts selected through the LINKO_AAPT2 / LINKO_APKSIGNER overrides.
"""
import importlib.util
import json
import os
import stat
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("linko_build", ROOT / "scripts" / "linko_build.py")
lb = importlib.util.module_from_spec(spec)
sys.modules["linko_build"] = lb
spec.loader.exec_module(lb)

CERT = "ab" * 32


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-q")
    return path


def commit(repo, n=1):
    for _ in range(n):
        (repo / "f.txt").write_text(os.urandom(8).hex())
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "c")
    return lb.git(repo, "rev-parse", "HEAD")


@pytest.fixture
def tools(tmp_path, monkeypatch):
    """Fake aapt2/apksigner. The fake APK is a zip whose 'meta' entry holds the badging to report."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    aapt = bindir / "aapt2"
    aapt.write_text("#!/usr/bin/env python3\nimport sys,zipfile,json\n"
                    "m=json.loads(zipfile.ZipFile(sys.argv[3]).read('meta'))\n"
                    "print(\"package: name='%s' versionCode='%s' versionName='%s'\"%(m['package'],m['code'],m['name']))\n"
                    "print('native-code: '+' '.join(\"'%s'\"%a for a in m['abis']))\n")
    signer = bindir / "apksigner"
    signer.write_text("#!/usr/bin/env python3\nimport sys,zipfile,json\n"
                      "m=json.loads(zipfile.ZipFile(sys.argv[3]).read('meta'))\n"
                      "if not m.get('signed',True): print('bad'); sys.exit(1)\n"
                      "print('Signer #1 certificate SHA-256 digest: %s')\n" % CERT)
    for tool in (aapt, signer):
        tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("LINKO_AAPT2", str(aapt))
    monkeypatch.setenv("LINKO_APKSIGNER", str(signer))


def make_apk(path, ver, package="com.linko.ssh", abis=("arm64-v8a",), signed=True, salt=""):
    meta = {"package": package, "code": ver["version_code"], "name": ver["version_name"], "abis": list(abis),
            "signed": signed}
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("meta", json.dumps(meta))
        z.writestr("salt", salt)
        for abi in abis:
            z.writestr("lib/%s/libapp.so" % abi, "x")
    return Path(path)


def builder(**kwargs):
    calls = []

    def build(repo, ver, env=None):
        calls.append(ver)
        return make_apk(Path(repo).parent / ("built%d.apk" % len(calls)), ver, **kwargs)
    build.calls = calls
    return build


# ---- versioning ----------------------------------------------------------------------------------------------------
def test_version_is_offset_above_published_and_monotonic(repo):
    seen = []
    for _ in range(4):
        commit(repo)
        seen.append(lb.version_for(lb.commit_count(repo))["version_code"])
    assert seen == sorted(set(seen)) and seen[0] > 74
    ver = lb.version_for(lb.commit_count(repo))
    assert ver["version_name"] == "2.11.%d" % ver["build"] and ver["version_code"] == ver["build"]
    assert lb.apk_name(ver["version_name"]) == "linko-ssh-2.11.%d-arm64.apk" % ver["build"]
    assert lb.APK_RE.match(lb.apk_name(ver["version_name"]))


# ---- delivery ------------------------------------------------------------------------------------------------------
def test_delivery_writes_apk_and_latest_txt_without_partials(repo, tmp_path, tools):
    commit(repo)
    out = tmp_path / "out"
    info = lb.deliver(repo, out, builder=builder())
    latest = lb.read_latest(out)
    apk = out / info["file"]
    assert apk.is_file() and latest["file"] == info["file"]
    assert latest["version"] == info["version"] and latest["commit"] == lb.git(repo, "rev-parse", "HEAD")
    assert int(latest["size"]) == apk.stat().st_size and latest["sha256"] == lb.sha256_file(apk)
    assert not [p for p in out.iterdir() if p.name.endswith(".partial")]


def test_same_commit_rerun_reuses_delivered_file(repo, tmp_path, tools):
    commit(repo)
    out = tmp_path / "out"
    first = builder()
    lb.deliver(repo, out, builder=first)
    before = (out / lb.read_latest(out)["file"]).read_bytes()
    second = builder(salt="different")
    info = lb.deliver(repo, out, builder=second)
    assert info.get("reused") and not second.calls
    assert (out / info["file"]).read_bytes() == before


def test_earlier_builds_are_kept_and_never_overwritten(repo, tmp_path, tools):
    commit(repo)
    out = tmp_path / "out"
    one = lb.deliver(repo, out, builder=builder())
    commit(repo)
    two = lb.deliver(repo, out, builder=builder())
    assert one["file"] != two["file"]
    assert {p.name for _, p in lb.delivered(out)} == {one["file"], two["file"]}
    assert lb.read_latest(out)["file"] == two["file"]
    # a different commit claiming an existing version name is refused, content untouched
    stale = out / one["file"]
    content = stale.read_bytes()
    sidecar = out / (one["file"] + ".json")
    rec = json.loads(sidecar.read_text())
    rec["commit"] = "0" * 40
    sidecar.write_text(json.dumps(rec))
    git(repo, "reset", "-q", "--hard", "HEAD~1")
    (out / "latest.txt").unlink()  # past the going-backwards guard: the name clash alone must refuse
    with pytest.raises(lb.BuildError, match="already exists"):
        lb.deliver(repo, out, builder=builder(salt="x"))
    assert stale.read_bytes() == content


def test_build_with_same_name_but_different_content_is_refused(repo, tmp_path, tools):
    commit(repo)
    out = tmp_path / "out"
    info = lb.deliver(repo, out, builder=builder())
    (out / (info["file"] + ".json")).unlink()  # lost sidecar: provenance unknown
    with pytest.raises(lb.BuildError, match="different content"):
        lb.deliver(repo, out, builder=builder(salt="other"))


def test_going_backwards_is_refused(repo, tmp_path, tools):
    commit(repo, 2)
    out = tmp_path / "out"
    lb.deliver(repo, out, builder=builder())
    git(repo, "reset", "-q", "--hard", "HEAD~1")
    with pytest.raises(lb.BuildError, match="backwards"):
        lb.deliver(repo, out, builder=builder())


def test_failed_build_leaves_output_untouched(repo, tmp_path, tools):
    commit(repo)
    out = tmp_path / "out"

    def boom(repo, ver, env=None):
        raise lb.BuildError("flutter build failed")
    with pytest.raises(lb.BuildError):
        lb.deliver(repo, out, builder=boom)
    assert not list(out.glob("*.apk")) and lb.read_latest(out) is None


@pytest.mark.parametrize("field, value, error", [
    ("version_name", "0.0.1", "versionName"),
    ("version_code", 1, "versionCode"),
])
def test_wrong_embedded_version_cannot_replace_latest(repo, tmp_path, tools, field, value, error):
    commit(repo)
    out = tmp_path / "out"
    old = lb.deliver(repo, out, builder=builder())
    commit(repo)

    def wrong_version(repo, version, env):
        return make_apk(tmp_path / "stale.apk", {**version, field: value})

    with pytest.raises(lb.BuildError, match=error):
        lb.deliver(repo, out, builder=wrong_version)
    assert lb.read_latest(out)["file"] == old["file"]
    assert list(out.glob("*.apk")) == [out / old["file"]]


# ---- deploy hooks ----------------------------------------------------------------------------------------------------
def deployed(repo, tmp_path, **kw):
    out = tmp_path / "out"
    lb.deliver(repo, out, builder=builder(**kw))
    return out


def test_health_passes_for_a_good_apk(repo, tmp_path, tools, monkeypatch, capsys):
    commit(repo)
    out = deployed(repo, tmp_path)
    monkeypatch.setenv("DEPLOY_COMMIT", "HEAD")
    lb.cmd_health(out, repo)
    assert "healthy" in capsys.readouterr().out


def test_health_cli_checks_the_requested_commit(repo, tmp_path, tools):
    published = commit(repo)
    out = deployed(repo, tmp_path)
    commit(repo)
    args = ["health", "--repo", str(repo), "--out", str(out)]
    assert lb.main([*args, "--commit", published]) == 0
    assert lb.main([*args, "--commit", "HEAD"]) == 1


def test_health_rejects_a_foreign_package_or_extra_abis_in_the_delivered_dir(repo, tmp_path, tools):
    commit(repo)
    out = deployed(repo, tmp_path)
    info = lb.read_latest(out)
    apk = out / info["file"]
    ver = {"version_code": int(info["version_code"]), "version_name": info["version"]}
    for kw, text in (({"package": "com.example.other"}, "package"), ({"abis": ("arm64-v8a", "x86_64")}, "arm64-v8a only")):
        make_apk(apk, ver, **kw)
        info.update(sha256=lb.sha256_file(apk), size=apk.stat().st_size)
        lb.write_latest(out, info)
        with pytest.raises(lb.BuildError, match=text):
            lb.cmd_health(out, repo)


@pytest.mark.parametrize("kw, text", [
    ({"package": "com.example.other"}, "package"),
    ({"abis": ("arm64-v8a", "x86_64")}, "arm64-only"),
])
def test_delivery_refuses_wrong_package_or_extra_abis(repo, tmp_path, tools, kw, text):
    commit(repo)
    with pytest.raises(lb.BuildError, match=text):
        lb.deliver(repo, tmp_path / "out", builder=builder(**kw))
    assert not list((tmp_path / "out").glob("*.apk"))


def test_health_rejects_hash_and_version_mismatch(repo, tmp_path, tools):
    commit(repo)
    out = deployed(repo, tmp_path)
    apk = out / lb.read_latest(out)["file"]
    apk.write_bytes(apk.read_bytes() + b"x")
    with pytest.raises(lb.BuildError, match="sha256"):
        lb.cmd_health(out, repo)
    commit(repo)  # HEAD now expects a higher versionCode than the delivered APK carries
    with pytest.raises(lb.BuildError, match="versionCode"):
        lb.cmd_health(out, repo)


@pytest.mark.parametrize("field, value, error", [
    ("version", "0.0.1", "version does not match"),
    ("version_code", "1", "versionCode does not match"),
    ("commit", "wrong", "commit does not match"),
    ("cert_sha256", "", "signing certificate differs"),
])
def test_health_checks_latest_metadata_against_the_apk_and_commit(
        repo, tmp_path, tools, field, value, error):
    commit(repo)
    out = deployed(repo, tmp_path)
    info = lb.read_latest(out)
    lb.write_latest(out, {**info, field: value})
    with pytest.raises(lb.BuildError, match=error):
        lb.cmd_health(out, repo)


def test_backup_and_rollback_restore_latest_and_remove_only_the_failed_apk(repo, tmp_path, tools, monkeypatch):
    commit(repo)
    out = tmp_path / "out"
    old = lb.deliver(repo, out, builder=builder())
    latest_before = (out / "latest.txt").read_text()
    monkeypatch.setenv("DEPLOY_BACKUP_DIR", str(tmp_path / "backup"))
    lb.cmd_backup(out)
    commit(repo)
    new = lb.deliver(repo, out, builder=builder())
    assert (out / new["file"]).exists()
    lb.cmd_rollback(out)
    assert not (out / new["file"]).exists() and not (out / (new["file"] + ".json")).exists()
    assert (out / old["file"]).exists()
    assert (out / "latest.txt").read_text() == latest_before


def test_rollback_with_no_previous_latest_removes_it(repo, tmp_path, tools, monkeypatch):
    commit(repo)
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setenv("DEPLOY_BACKUP_DIR", str(tmp_path / "backup"))
    lb.cmd_backup(out)
    info = lb.deliver(repo, out, builder=builder())
    lb.cmd_rollback(out)
    assert not (out / info["file"]).exists() and not (out / "latest.txt").exists()


def test_rollback_without_backup_is_a_safe_noop(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DEPLOY_BACKUP_DIR", str(tmp_path / "empty"))
    out = tmp_path / "out"
    out.mkdir()
    (out / "keep.txt").write_text("x")
    lb.cmd_rollback(out)
    assert "nothing to roll back" in capsys.readouterr().out
    assert (out / "keep.txt").exists()


# ---- detached deploy -------------------------------------------------------------------------------------------------
class FakeProc:
    pid = 4242


def test_deploy_returns_at_once_with_a_detached_locked_job(repo, tmp_path, monkeypatch, capsys):
    commit(repo)
    out = tmp_path / "out"
    seen = {}

    def popen(argv, **kw):
        seen["argv"], seen["kw"] = argv, kw
        assert lb.build_running(out)  # lock is held across the handoff
        return FakeProc()

    monkeypatch.setattr(lb.subprocess, "Popen", popen)
    lb.cmd_deploy(repo, out, "HEAD")
    assert "build-job" in seen["argv"]
    assert seen["kw"]["start_new_session"] is True and seen["kw"]["pass_fds"]
    assert lb.read_status(out)["state"] == "running"
    assert "started in the background" in capsys.readouterr().out


def test_deploy_is_a_noop_while_a_build_holds_the_lock(repo, tmp_path, monkeypatch, capsys):
    out = tmp_path / "out"
    fd = lb.open_lock(out)
    assert lb.try_lock(fd)
    try:
        monkeypatch.setattr(lb.subprocess, "Popen", lambda *a, **k: pytest.fail("second build started"))
        lb.cmd_deploy(repo, out, "HEAD")
        assert "already running" in capsys.readouterr().out
    finally:
        os.close(fd)
    assert not lb.build_running(out)


def test_health_and_rollback_tolerate_a_build_in_progress(repo, tmp_path, monkeypatch, capsys):
    out = tmp_path / "out"
    monkeypatch.setenv("DEPLOY_BACKUP_DIR", str(tmp_path / "backup"))
    fd = lb.open_lock(out)
    assert lb.try_lock(fd)
    try:
        lb.write_status(out, "running")
        lb.cmd_health(out, repo)  # no latest.txt yet, but a build is running
        lb.cmd_rollback(out)
        assert "in progress" in capsys.readouterr().out
    finally:
        os.close(fd)


def test_health_passes_before_the_first_delivery(repo, tmp_path, capsys):
    out = tmp_path / "out"
    out.mkdir()
    lb.cmd_health(out, repo)
    assert "first delivery" in capsys.readouterr().out


def test_health_fails_when_latest_is_missing_but_apks_exist(repo, tmp_path, tools):
    commit(repo)
    out = deployed(repo, tmp_path)
    (out / "latest.txt").unlink()
    with pytest.raises(lb.BuildError, match="latest.txt is missing"):
        lb.cmd_health(out, repo)


def test_failed_build_job_is_reported_by_health(repo, tmp_path, monkeypatch):
    commit(repo)
    out = tmp_path / "out"
    fd = lb.open_lock(out)
    assert lb.try_lock(fd)
    monkeypatch.setenv("LINKO_LOCK_FD", str(fd))

    def boom(*a, **k):
        raise lb.BuildError("flutter build failed (exit 1)")

    monkeypatch.setattr(lb, "deliver", boom)
    monkeypatch.setattr(lb, "build_env", lambda r: {})
    with pytest.raises(lb.BuildError):
        lb.cmd_build_job(repo, out, "HEAD")
    os.close(fd)
    with pytest.raises(lb.BuildError, match="last build failed"):
        lb.cmd_health(out, repo)


def test_health_fails_if_the_job_died_without_a_result(repo, tmp_path):
    out = tmp_path / "out"
    lb.write_status(out, "running")  # nobody holds the lock: killed (e.g. OOM)
    with pytest.raises(lb.BuildError, match="died"):
        lb.cmd_health(out, repo)


def test_health_fails_if_completed_job_has_no_artifact(repo, tmp_path):
    out = tmp_path / "out"
    lb.write_status(out, "ok", file="missing.apk")
    with pytest.raises(lb.BuildError, match="latest.txt is missing"):
        lb.cmd_health(out, repo)


def test_successful_build_job_records_ok(repo, tmp_path, tools, monkeypatch):
    commit(repo)
    out = tmp_path / "out"
    fd = lb.open_lock(out)
    assert lb.try_lock(fd)
    monkeypatch.setenv("LINKO_LOCK_FD", str(fd))
    real = lb.deliver
    monkeypatch.setattr(lb, "deliver", lambda r, o, c, env=None: real(r, o, c, builder=builder()))
    monkeypatch.setattr(lb, "build_env", lambda r: {})
    lb.cmd_build_job(repo, out, "HEAD")
    os.close(fd)
    assert lb.read_status(out)["state"] == "ok"
    lb.cmd_health(out, repo)


def test_gradle_heap_stays_low():
    props = (Path(__file__).resolve().parents[1] / "android" / "gradle.properties").read_text()
    jvm_args = next(line.partition("=")[2].split() for line in props.splitlines()
                    if line.startswith("org.gradle.jvmargs="))
    assert "org.gradle.workers.max=1" in props
    assert "org.gradle.daemon=false" in props
    assert "-Xmx1100m" in jvm_args
    assert "-XX:ActiveProcessorCount=1" in jvm_args
    assert "-XX:+UseSerialGC" in jvm_args


# ---- deploy configuration ----------------------------------------------------------------------------------------------
def test_deploy_config_uses_argv_arrays_for_all_four_commands():
    config = json.loads((ROOT / ".linko-deploy.json").read_text())
    for key in ("deploy_command", "backup_command", "health_command", "rollback_command"):
        argv = config[key]
        assert isinstance(argv, list) and all(isinstance(a, str) for a in argv)
        assert os.path.isabs(argv[0]) and "$" not in "".join(argv)
        assert (ROOT / argv[argv.index("scripts/linko_build.py")]).is_file()


def test_no_apk_is_tracked_in_git():
    files = subprocess.run(["git", "-C", str(ROOT), "ls-files"], capture_output=True, text=True).stdout.split()
    assert not [f for f in files if f.endswith(".apk")]


def test_unsigned_apk_is_refused_at_delivery(repo, tmp_path, tools):
    commit(repo)
    with pytest.raises(lb.BuildError, match="apksigner"):
        lb.deliver(repo, tmp_path / "out", builder=builder(signed=False))
    assert not list((tmp_path / "out").glob("*.apk"))
