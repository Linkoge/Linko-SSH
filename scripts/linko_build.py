#!/usr/bin/env python3
"""Repeatable Linko test-APK build and delivery (stdlib only).

Subcommands (all configuration is explicit; nothing relies on an interactive shell):

  version   print the deterministic version for a commit
  build     build the release ARM64 APK and deliver it atomically into --out (foreground)
  deploy    start `build` as a detached background job (own session, log + lock + status under
            <out>/.build/) and return at once; a second deploy while one runs is a no-op
  backup    save latest.txt (and the list of delivered APKs) into $DEPLOY_BACKUP_DIR
  health    passes while a build runs or before the first delivery, fails on a failed build, else
            verifies the newest delivered APK against latest.txt and the expected version
  rollback  restore latest.txt and remove only the APK a failed deploy created (no-op if nothing to undo)

It never publishes, pushes or deploys anywhere: the only writes are the output
directory, the build tree and (for backup/rollback) $DEPLOY_BACKUP_DIR.

Version: build = OFFSET + first-parent commit count of the commit. versionCode is
the build number and versionName is 2.11.<build>, so every merged iteration gets
a higher pair with nobody editing anything, and the same commit always gets the
same pair (a re-run reuses the delivered file). pubspec.yaml's version is not
the source for test builds; --build-name/--build-number override it.
"""
import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

OFFSET = 100  # above the last published versionCode (74)
NAME_PREFIX = "2.11"
APPLICATION_ID = "com.linko.ssh"
DEFAULT_OUT = "/home/coding/linko-apk"
APK_RE = re.compile(r"^linko-ssh-(\d+\.\d+)\.(\d+)-arm64\.apk$")
BUILD_TIMEOUT = 20 * 60
TOOL_TIMEOUT = 120


class BuildError(Exception):
    pass


# ---- version -------------------------------------------------------------------------------------------------------
def git(repo, *args):
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=60)
    if done.returncode != 0:
        raise BuildError("git %s failed: %s" % (" ".join(args), done.stderr.strip()))
    return done.stdout.strip()


def commit_count(repo, commit="HEAD"):
    if git(repo, "rev-parse", "--is-shallow-repository") == "true":
        raise BuildError("shallow clone: the commit count (and so the version) would be wrong")
    return int(git(repo, "rev-list", "--first-parent", "--count", commit))


def version_for(count):
    build = OFFSET + count
    return {"build": build, "version_code": build, "version_name": "%s.%d" % (NAME_PREFIX, build)}


def apk_name(version_name):
    return "linko-ssh-%s-arm64.apk" % version_name


# ---- environment ---------------------------------------------------------------------------------------------------
def sdk_root(env=os.environ):
    for key in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        if env.get(key) and Path(env[key]).is_dir():
            return Path(env[key])
    for guess in (Path.home() / "Android" / "Sdk", Path("/home/coding/Android/Sdk")):
        if guess.is_dir():
            return guess
    raise BuildError("Android SDK not found (set ANDROID_HOME)")


def build_tool(name, env=os.environ):
    override = env.get("LINKO_" + name.upper().replace("-", "_"))
    if override:
        return override
    tools = sorted((sdk_root(env) / "build-tools").glob("*/" + name),
                   key=lambda p: [int(x) if x.isdigit() else 0 for x in re.split(r"[.\-]", p.parent.name)])
    if not tools:
        raise BuildError("%s not found in the Android build-tools" % name)
    return str(tools[-1])


def java_home(env=os.environ):
    if env.get("JAVA_HOME") and (Path(env["JAVA_HOME"]) / "bin" / "java").exists():
        return env["JAVA_HOME"]
    for cand in sorted(Path("/usr/lib/jvm").glob("*17*")):
        if (cand / "bin" / "java").exists():
            return str(cand)
    java = shutil.which("java")
    if java:
        return str(Path(java).resolve().parent.parent)
    raise BuildError("Java 17 not found (set JAVA_HOME)")


def flutter_bin(repo, env=os.environ):
    for cand in (env.get("FLUTTER_BIN"), "/home/coding/tools/flutter/bin/flutter", str(Path(repo) / "sdk/flutter/bin/flutter")):
        if cand and Path(cand).exists():
            return cand
    raise BuildError("flutter not found (set FLUTTER_BIN)")


def build_env(repo, base=os.environ):
    env = dict(base)
    home = java_home(base)
    sdk = str(sdk_root(base))
    flutter = flutter_bin(repo, base)
    env.update(JAVA_HOME=home, ANDROID_HOME=sdk, ANDROID_SDK_ROOT=sdk, CI="true",
               PATH=os.pathsep.join([str(Path(flutter).parent), str(Path(home) / "bin"),
                                     str(Path(sdk) / "platform-tools"), "/usr/local/bin", "/usr/bin", "/bin"]))
    return env


def run(argv, cwd=None, env=None, timeout=TOOL_TIMEOUT):
    done = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
    return done.returncode, done.stdout + done.stderr


# ---- APK inspection ------------------------------------------------------------------------------------------------
def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def cert_sha256(apk, env=os.environ):
    code, out = run([build_tool("apksigner", env), "verify", "--print-certs", str(apk)], timeout=TOOL_TIMEOUT)
    if code != 0:
        raise BuildError("apksigner verify failed: " + out.strip()[:300])
    match = re.search(r"certificate SHA-256 digest: ([0-9a-f]+)", out)
    if not match:
        raise BuildError("no signing certificate in " + str(apk))
    return match.group(1)


def badging(apk, env=os.environ):
    code, out = run([build_tool("aapt2", env), "dump", "badging", str(apk)], timeout=TOOL_TIMEOUT)
    if code != 0:
        raise BuildError("aapt2 dump badging failed: " + out.strip()[:300])
    pkg = re.search(r"package: name='([^']*)' versionCode='(\d+)' versionName='([^']*)'", out)
    if not pkg:
        raise BuildError("cannot read package info from " + str(apk))
    native = re.search(r"native-code: ((?:'[^']*'\s*)+)", out)
    return {"package": pkg[1], "version_code": int(pkg[2]), "version_name": pkg[3],
            "abis": re.findall(r"'([^']*)'", native[1]) if native else []}


def lib_abis(apk):
    with zipfile.ZipFile(apk) as z:
        return sorted({n.split("/")[1] for n in z.namelist() if n.startswith("lib/") and n.count("/") >= 2})


def largest_entries(apk, count=8):
    with zipfile.ZipFile(apk) as z:
        entries = sorted(z.infolist(), key=lambda i: -i.compress_size)[:count]
    return [(i.filename, i.compress_size) for i in entries]


# ---- latest.txt ----------------------------------------------------------------------------------------------------
LATEST_KEYS = ("file", "version", "version_code", "commit", "size", "sha256", "cert_sha256")


def read_latest(out):
    path = Path(out) / "latest.txt"
    if not path.is_file():
        return None
    data = {}
    for line in path.read_text().splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            data[key.strip()] = value.strip()
    return data


def atomic_write(path, data, mode="w"):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".partial", dir=str(path.parent))
    try:
        with os.fdopen(fd, mode) as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_latest(out, info):
    atomic_write(Path(out) / "latest.txt", "".join("%s=%s\n" % (k, info[k]) for k in LATEST_KEYS))


def delivered(out):
    """(versionCode, path) of every delivered APK, oldest first."""
    found = []
    for path in Path(out).glob("linko-ssh-*-arm64.apk"):
        match = APK_RE.match(path.name)
        if match:
            found.append((int(match[2]), path))
    return sorted(found)


# ---- build ---------------------------------------------------------------------------------------------------------
def signing_description(repo):
    props = Path(repo) / "android" / "key.properties"
    return "release key from android/key.properties" if props.exists() else "default debug key (~/.android/debug.keystore)"


def verify_apk(apk, expected, env=os.environ):
    """Validate the signed artifact before updating publication metadata."""
    meta = badging(apk, env)
    if meta["package"] != APPLICATION_ID:
        raise BuildError("APK has package %s, expected %s" % (meta["package"], APPLICATION_ID))
    if meta["version_code"] != expected["version_code"]:
        raise BuildError("APK versionCode is %s, expected %s" % (meta["version_code"], expected["version_code"]))
    if meta["version_name"] != expected["version_name"]:
        raise BuildError("APK versionName is %s, expected %s" % (meta["version_name"], expected["version_name"]))
    entries = lib_abis(apk)
    if meta["abis"] != ["arm64-v8a"] or entries != ["arm64-v8a"]:
        raise BuildError("APK must be arm64-only (arm64-v8a only): %s / %s" % (meta["abis"], entries))
    return cert_sha256(apk, env)


def deliver(repo, out, commit="HEAD", builder=None, env=None):
    """Build (or reuse) the APK for [commit] and deliver it into [out]. Returns the info dict."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    full_commit = git(repo, "rev-parse", commit)
    ver = version_for(commit_count(repo, commit))
    name = apk_name(ver["version_name"])
    target = out / name
    sidecar = out / (name + ".json")

    latest = read_latest(out)
    if latest and int(latest["version_code"]) > ver["version_code"]:
        raise BuildError("refusing to go backwards: latest.txt is %s, this commit is %s"
                         % (latest["version"], ver["version_name"]))

    if target.exists():
        recorded = json.loads(sidecar.read_text()) if sidecar.exists() else None
        if recorded and recorded.get("commit") == full_commit and recorded.get("sha256") == sha256_file(target):
            cert = verify_apk(target, ver, env or os.environ)
            info = {**recorded, "version": ver["version_name"], "version_code": ver["version_code"],
                    "file": name, "size": target.stat().st_size, "cert_sha256": cert, "reused": True}
            write_latest(out, info)
            return info
        if recorded and recorded.get("commit") != full_commit:
            raise BuildError("%s already exists from commit %s; refusing to overwrite it" % (name, recorded.get("commit", "?")[:10]))

    built = (builder or default_builder)(repo, ver, env)
    digest = sha256_file(built)
    if target.exists() and sha256_file(target) != digest:
        raise BuildError("%s already exists with different content; refusing to overwrite it" % name)
    cert = verify_apk(built, ver, env or os.environ)
    info = {"file": name, "version": ver["version_name"], "version_code": ver["version_code"], "commit": full_commit,
            "size": built.stat().st_size, "sha256": digest, "cert_sha256": cert}
    if not target.exists():
        atomic_write(sidecar, json.dumps(info, indent=1) + "\n")
        tmp = out / ("." + name + ".partial")
        shutil.copyfile(built, tmp)
        os.replace(tmp, target)
    write_latest(out, info)
    return info


def default_builder(repo, ver, env=None):
    env = env or build_env(repo)
    flutter = flutter_bin(repo, env)
    argv = [flutter, "build", "apk", "--release", "--target-platform", "android-arm64",
            "--build-name", ver["version_name"], "--build-number", str(ver["build"])]
    code, text = run(argv, cwd=str(repo), env=env, timeout=BUILD_TIMEOUT)
    sys.stderr.write(text[-4000:])
    if code != 0:
        raise BuildError("flutter build failed (exit %d)" % code)
    apk = Path(repo) / "build" / "app" / "outputs" / "flutter-apk" / "app-release.apk"
    if not apk.is_file():
        raise BuildError("APK not found at %s" % apk)
    return apk


# ---- detached build job --------------------------------------------------------------------------------------------
def job_dir(out):
    return Path(out) / ".build"


def write_status(out, state, **extra):
    d = job_dir(out)
    d.mkdir(parents=True, exist_ok=True)
    atomic_write(d / "status.json", json.dumps({"state": state, **extra}))


def read_status(out):
    try:
        return json.loads((job_dir(out) / "status.json").read_text())
    except (OSError, ValueError):
        return None


def open_lock(out):
    d = job_dir(out)
    d.mkdir(parents=True, exist_ok=True)
    return os.open(str(d / "build.lock"), os.O_RDWR | os.O_CREAT, 0o644)


def try_lock(fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def build_running(out):
    """True while some process holds the build lock (the lock dies with its holder, even on SIGKILL)."""
    if not (job_dir(out) / "build.lock").exists():
        return False
    fd = open_lock(out)
    try:
        if try_lock(fd):
            return False
        return True
    finally:
        os.close(fd)


def cmd_deploy(repo, out, commit):
    """Start the build as a detached job and return immediately."""
    fd = open_lock(out)
    if not try_lock(fd):
        os.close(fd)
        print("a build is already running; not starting another")
        return
    log = job_dir(out) / "build.log"
    argv = [sys.executable, "-I", str(Path(__file__).resolve()), "build-job",
            "--repo", str(repo), "--out", str(out), "--commit", commit]
    try:
        write_status(out, "running", commit=commit, started=time.time())
        with open(log, "ab") as logf:
            # The child inherits the locked descriptor, so the lock outlives this process with no gap.
            proc = subprocess.Popen(argv, cwd=str(repo), stdin=subprocess.DEVNULL, stdout=logf, stderr=logf,
                                    start_new_session=True, pass_fds=(fd,), env={**os.environ, "LINKO_LOCK_FD": str(fd)})
    except OSError:
        write_status(out, "failed", error="could not start the build job")
        raise
    finally:
        os.close(fd)
    print("build started in the background (pid %d); log: %s" % (proc.pid, log))


def cmd_build_job(repo, out, commit):
    fd = int(os.environ.get("LINKO_LOCK_FD", "-1"))
    if fd < 0 or not _is_locked_by_us(fd):
        raise BuildError("build-job is started by `deploy`")
    try:
        info = deliver(repo, out, commit, env=build_env(repo))
    except BaseException as error:
        write_status(out, "failed", error=str(error) or type(error).__name__, finished=time.time())
        raise
    write_status(out, "ok", file=info["file"], finished=time.time())
    print("delivered %s" % info["file"])


def _is_locked_by_us(fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # re-locking our own open file description succeeds
        return True
    except OSError:
        return False


# ---- deploy hooks --------------------------------------------------------------------------------------------------
def backup_dir():
    value = os.environ.get("DEPLOY_BACKUP_DIR")
    if not value:
        raise BuildError("DEPLOY_BACKUP_DIR is not set")
    path = Path(value)
    path.mkdir(parents=True, exist_ok=True)
    return path


def cmd_backup(out):
    dest = backup_dir()
    latest = Path(out) / "latest.txt"
    if latest.is_file():
        shutil.copyfile(latest, dest / "latest.txt.bak")
        (dest / "latest.absent").unlink(missing_ok=True)
    else:
        (dest / "latest.txt.bak").unlink(missing_ok=True)
        (dest / "latest.absent").write_text("latest.txt did not exist\n")
    (dest / "apks.before").write_text("".join(p.name + "\n" for _, p in delivered(out)))
    print("backed up %s" % latest)


def cmd_rollback(out):
    dest = backup_dir()
    out = Path(out)
    if build_running(out):
        print("a build is still running; nothing to roll back yet")
        return
    before_file = dest / "apks.before"
    if not before_file.is_file():
        print("no backup record in %s; nothing to roll back" % dest)
        return
    before = set(before_file.read_text().split())
    for _, path in delivered(out):
        if path.name not in before:  # created by the failed deploy; earlier builds are never touched
            path.unlink()
            (out / (path.name + ".json")).unlink(missing_ok=True)
            print("removed %s" % path.name)
    bak = dest / "latest.txt.bak"
    if bak.is_file():
        atomic_write(out / "latest.txt", bak.read_text())
    elif (dest / "latest.absent").exists():
        (out / "latest.txt").unlink(missing_ok=True)
    print("restored latest.txt")


def cmd_health(out, repo, commit=None):
    out = Path(out)
    if build_running(out):
        print("healthy: a build is in progress")
        return
    status = read_status(out)
    if status and status.get("state") == "failed":
        raise BuildError("last build failed: %s (log: %s)" % (status.get("error"), job_dir(out) / "build.log"))
    if status and status.get("state") == "running":
        raise BuildError("build job died without finishing (log: %s)" % (job_dir(out) / "build.log"))
    latest = read_latest(out)
    problems = []
    if not latest:
        if not status and not delivered(out):
            print("healthy: no APK delivered yet (first delivery pending)")
            return
        raise BuildError("latest.txt is missing in %s" % out)
    apk = out / latest.get("file", "")
    if not apk.is_file():
        raise BuildError("latest.txt names %s, which does not exist" % latest.get("file"))
    newest = delivered(out)[-1][1] if delivered(out) else None
    if newest is None or newest.name != apk.name:
        problems.append("newest APK is %s, latest.txt says %s" % (newest and newest.name, apk.name))
    if sha256_file(apk) != latest.get("sha256"):
        problems.append("sha256 does not match latest.txt")
    if apk.stat().st_size != int(latest.get("size", -1)):
        problems.append("size does not match latest.txt")
    commit = git(repo, "rev-parse", commit or os.environ.get("DEPLOY_COMMIT") or "HEAD")
    expected = version_for(commit_count(repo, commit))
    cert = verify_apk(apk, expected)
    if latest.get("commit") != commit:
        problems.append("commit does not match latest.txt")
    if latest.get("version") != expected["version_name"]:
        problems.append("version does not match latest.txt")
    if latest.get("version_code") != str(expected["version_code"]):
        problems.append("versionCode does not match latest.txt")
    if apk.name != apk_name(expected["version_name"]):
        problems.append("APK filename does not match the expected version")
    if cert != latest.get("cert_sha256"):
        problems.append("signing certificate differs from latest.txt")
    if problems:
        raise BuildError("health check failed: " + "; ".join(problems))
    print("healthy: %s versionCode=%s cert=%s" % (apk.name, expected["version_code"], cert))


# ---- cli -----------------------------------------------------------------------------------------------------------
def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("version", "build", "build-job", "deploy", "backup", "health", "rollback"):
        p = sub.add_parser(name)
        p.add_argument("--repo", default=os.environ.get("DEPLOY_REPO") or ".")
        p.add_argument("--out", default=os.environ.get("LINKO_APK_DIR") or DEFAULT_OUT)
        p.add_argument("--commit", default=os.environ.get("DEPLOY_COMMIT") or "HEAD")
    args = parser.parse_args(argv)
    repo = Path(args.repo).resolve()
    try:
        if args.command == "version":
            ver = version_for(commit_count(repo, args.commit))
            print(json.dumps({**ver, "file": apk_name(ver["version_name"])}))
        elif args.command == "deploy":
            cmd_deploy(repo, Path(args.out), args.commit)
        elif args.command == "build-job":
            cmd_build_job(repo, Path(args.out), args.commit)
        elif args.command == "build":
            env = build_env(repo)
            info = deliver(repo, args.out, args.commit, env=env)
            apk = Path(args.out) / info["file"]
            print("APK:     %s%s" % (apk, "  (already delivered for this commit; reused)" if info.get("reused") else ""))
            print("Version: %s (versionCode %s)" % (info["version"], info["version_code"]))
            print("Bytes:   %s" % info["size"])
            print("SHA-256 (APK):         %s" % info["sha256"])
            print("Signing cert SHA-256:  %s" % info["cert_sha256"])
            print("Signed with: %s" % signing_description(repo))
            print("Largest entries (compressed): " + ", ".join("%s=%d" % e for e in largest_entries(apk)))
        elif args.command == "backup":
            cmd_backup(args.out)
        elif args.command == "health":
            cmd_health(args.out, repo, args.commit)
        elif args.command == "rollback":
            cmd_rollback(args.out)
    except (BuildError, subprocess.TimeoutExpired, OSError) as error:
        print("error: %s" % error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
