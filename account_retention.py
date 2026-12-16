#!/usr/bin/env python3
"""Configure and safely synchronize Chatmail's inactive-account retention."""
from __future__ import annotations

import argparse
import base64
import configparser
import contextlib
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import signal
import stat
import subprocess
import sys
import uuid

KEY = "delete_inactive_users_after"
DEFAULT_DAYS = 365
MAX_CONFIG_BYTES = 1024 * 1024


class RetentionError(Exception):
    pass


def days(value):
    if not re.fullmatch(r"[1-9][0-9]{0,8}", str(value)):
        raise ValueError("days must be an integer between 1 and 999999999")
    return int(value)


def parse(data):
    parser = configparser.ConfigParser(interpolation=None, strict=True)
    parser.optionxform = str
    try:
        parser.read_string(data.decode("utf-8"))
        if not parser.has_section("params") or not parser["params"].get("mail_domain"):
            raise ValueError("missing [params] or mail_domain")
        if any(key.lower() == KEY and key != KEY for key in parser["params"]):
            raise ValueError("incorrectly capitalized retention key")
        days(parser["params"].get(KEY, "90"))
    except (configparser.Error, UnicodeError, ValueError) as exc:
        # Parser exceptions can contain configuration contents. Do not expose them.
        raise RetentionError("invalid Chatmail INI configuration") from exc
    return parser


def patch_config(data, value, preserve=False):
    value = days(value)
    parser = parse(data)
    if preserve and KEY in parser["params"]:
        return data
    lines = data.decode("utf-8").splitlines(keepends=True)
    newline = "\r\n" if b"\r\n" in data else "\n"
    inside = False
    start = None
    found = None
    for i, line in enumerate(lines):
        section = re.fullmatch(r"\s*\[([^]]+)\]\s*(?:[#;].*)?", line.rstrip("\r\n"))
        if section:
            inside = section[1] == "params"
            if inside:
                start = i
        elif inside and re.match(r"\s*" + KEY + r"\s*=", line):
            found = i
    if start is None:
        raise RetentionError("cannot locate [params] section")
    setting = f"{KEY} = {value}{newline}"
    if found is None:
        if not lines[start].endswith(("\n", "\r")):
            lines[start] += newline
        lines.insert(start + 1, setting)
    else:
        lines[found] = setting
    result = "".join(lines).encode("utf-8")
    updated = parse(result)
    before = {s: dict(parser[s]) for s in parser.sections()}
    after = {s: dict(updated[s]) for s in updated.sections()}
    before["params"].pop(KEY, None)
    after["params"].pop(KEY, None)
    if before != after:
        raise RetentionError("configuration edit would change unrelated settings")
    return result


def digest(data):
    return hashlib.sha256(data).hexdigest()


@contextlib.contextmanager
def lock_files(views):
    """Deduplicate shared inodes; retain file descriptors throughout rollback."""
    with contextlib.ExitStack() as stack:
        by_inode = {}
        result = {}
        for role, path in views.items():
            fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
            stream = os.fdopen(fd, "r+b")
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_CONFIG_BYTES:
                stream.close()
                raise RetentionError(f"not a supported regular configuration file: {role}")
            identity = (info.st_dev, info.st_ino)
            if identity in by_inode:
                stream.close()
                result[role] = by_inode[identity]
                continue
            stack.enter_context(stream)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RetentionError(f"configuration is locked: {role}") from exc
            snapshot = {"stream": stream, "data": stream.read(), "stat": info}
            parse(snapshot["data"])
            result[role] = by_inode[identity] = snapshot
        yield result


def rewrite(stream, data):
    # Replacing a bind-mounted file would leave the running mount on its old inode.
    stream.seek(0)
    stream.write(data)
    stream.truncate()
    stream.flush()
    os.fsync(stream.fileno())


def private_write(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def save_manifest(path, record):
    with path.open("r+b") as stream:
        rewrite(stream, (json.dumps(record, indent=2) + "\n").encode())


# Execute with the interpreter belonging to the installed expiration command.
# Only policy values and error classes cross stdout, never raw configuration.
VALIDATE = r'''
import base64, hashlib, json, os, sys, tempfile
from pathlib import Path
try:
    from chatmaild.config import read_config
    payload = json.load(sys.stdin)
    result = {}
    for role, encoded in payload["documents"].items():
        data = base64.b64decode(encoded)
        with tempfile.NamedTemporaryFile("wb", prefix="chatmail-retention-", delete=False) as f:
            f.write(data)
            temporary = f.name
        try:
            config = read_config(temporary)
            result[role] = {"days": config.delete_inactive_users_after,
                            "mail_days": str(config.delete_mails_after),
                            "large_mail_days": str(config.delete_large_after)}
        finally:
            os.unlink(temporary)
    for path, expected in payload["actual"].items():
        if hashlib.sha256(Path(path).read_bytes()).hexdigest() != expected:
            raise RuntimeError("configuration changed during synchronization")
    print(json.dumps({"ok": True, "values": result}))
except Exception as error:
    print(json.dumps({"ok": False, "error": type(error).__name__}))
    sys.exit(1)
'''


class Live:
    def __init__(self, container="chatmail"):
        self.container = container
        template = ('{"id":{{json .Id}},"image":{{json .Image}},'
                    '"running":{{json .State.Running}},"pid":{{json .State.Pid}},'
                    '"mounts":{{json .Mounts}}}')
        try:
            self.info = json.loads(self.command(["docker", "inspect", "--format", template, container]))
        except (ValueError, KeyError) as exc:
            raise RetentionError("cannot inspect the selected container") from exc
        if not self.info.get("running") or not self.info.get("pid"):
            raise RetentionError("selected container is not running")
        pid = self.info["pid"]
        cgroup = Path(f"/proc/{pid}/cgroup").read_text()
        if self.info["id"] not in cgroup:
            raise RetentionError("run this command on the Linux host running the Docker daemon")
        self.root = Path(f"/proc/{pid}/root")
        self.mounted = "/etc/chatmail/chatmail.ini"
        mounts = []
        for mount in self.info["mounts"]:
            dest = PurePosixPath(mount["Destination"])
            try:
                relative = PurePosixPath(self.mounted).relative_to(dest)
            except ValueError:
                continue
            if mount["Type"] == "bind":
                mounts.append((len(dest.parts), mount, relative))
        if not mounts:
            raise RetentionError("a persistent bind mount for /etc/chatmail/chatmail.ini is required")
        _, mount, relative = max(mounts, key=lambda value: value[0])
        self.writable = mount.get("RW", False)
        self.source = Path(mount["Source"]) / str(relative)
        unit = self.exec(["systemctl", "show", "chatmail-expire.service", "--property=ExecStart", "--value"])
        match = re.search(r"argv\[\]=(.*?)\s*;", unit)
        try:
            argv = shlex.split(match[1]) if match else []
        except ValueError as exc:
            raise RetentionError("unsupported expiration service command") from exc
        if len(argv) < 2 or PurePosixPath(argv[0]).name != "chatmail-expire":
            raise RetentionError("unsupported expiration service command")
        self.runtime = self.absolute(argv[1])
        executable = self.root / self.absolute(argv[0]).lstrip("/")
        with executable.open("rb") as stream:
            shebang = stream.readline(1024).decode("utf-8").strip()
        interpreter = shlex.split(shebang[2:]) if shebang.startswith("#!") else []
        if len(interpreter) != 1 or not re.fullmatch(r"python[0-9.]*", PurePosixPath(interpreter[0]).name):
            raise RetentionError("expiration command does not advertise a supported Python interpreter")
        self.python = self.absolute(interpreter[0])
        self.views = {"persistent": self.source,
                      "mounted": self.root / self.mounted.lstrip("/"),
                      "runtime": self.root / self.runtime.lstrip("/")}

    @staticmethod
    def absolute(value):
        path = PurePosixPath(value)
        if not path.is_absolute() or ".." in path.parts or "\x00" in value:
            raise RetentionError("unsupported configuration path")
        return str(path)

    @staticmethod
    def command(argv, data=None, allowed=(0,)):
        try:
            result = subprocess.run(argv, input=data, text=True, capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RetentionError(f"cannot run {argv[0]} ({type(exc).__name__})") from exc
        if result.returncode not in allowed:
            raise RetentionError(f"{argv[0]} operation failed (exit {result.returncode}); inspect service logs")
        return result.stdout

    def exec(self, argv, data=None, allowed=(0,)):
        return self.command(["docker", "exec", "-i", self.container, *argv], data, allowed)

    def idle(self):
        state = self.exec(["systemctl", "is-active", "chatmail-expire.service"], allowed=(0, 3)).strip()
        if state != "inactive":
            raise RetentionError(f"expiration service must be inactive before updating (state: {state})")

    def stable(self):
        pid = self.command(["docker", "inspect", "--format", "{{.State.Pid}}", self.container]).strip()
        if pid != str(self.info["pid"]):
            raise RetentionError("container restarted during configuration synchronization")

    def validate(self, documents):
        payload = {"documents": {role: base64.b64encode(data).decode() for role, data in documents.items()},
                   "actual": {self.mounted: digest(documents["mounted"]),
                              self.runtime: digest(documents["runtime"])}}
        response = self.exec([self.python, "-c", VALIDATE], json.dumps(payload), allowed=(0, 1))
        try:
            result = json.loads(response)
            if not result["ok"]:
                raise RetentionError("installed Chatmail rejected configuration: " + result["error"])
            return result["values"]
        except (ValueError, KeyError, TypeError) as exc:
            raise RetentionError("installed Chatmail did not return valid policy verification") from exc


def read_views(live):
    result = {}
    for role, path in live.views.items():
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_CONFIG_BYTES:
            raise RetentionError(f"unsupported configuration file: {role}")
        result[role] = path.read_bytes()
        parse(result[role])
    return result


def audit(live):
    documents = read_views(live)
    values = live.validate(documents)
    live.stable()
    return {"container": live.container, "persistent_config": str(live.source),
            "mounted_config": live.mounted, "expiration_config": live.runtime,
            "values": values,
            "synchronized": len({value["days"] for value in values.values()}) == 1}


def apply(live, value=DEFAULT_DAYS, restore=None):
    live.idle()
    if not getattr(live, "writable", True):
        raise RetentionError("the Chatmail configuration mount is read-only")
    read_views(live)
    with lock_files(live.views) as snapshots:
        before = {role: item["data"] for role, item in snapshots.items()}
        baseline = live.validate(before)
        if restore:
            previous = json.loads((restore / "manifest.json").read_text())
            if (previous.get("state") != "verified" or previous.get("source") != str(live.source)
                    or previous.get("image") != live.info["image"]
                    or previous.get("runtime") != live.runtime):
                raise RetentionError("backup does not match this deployment or is not verified")
            for role, data in before.items():
                if digest(data) != previous["after_hashes"][role]:
                    raise RetentionError("configuration changed since backup; refusing to overwrite it")
            after = {role: (restore / (role + ".ini")).read_bytes() for role in before}
            if any(digest(after[role]) != previous["before_hashes"][role] for role in before):
                raise RetentionError("backup integrity check failed")
            expected_days = {role: previous["before_values"][role]["days"] for role in before}
        else:
            after = {role: patch_config(data, value) for role, data in before.items()}
            expected_days = {role: days(value) for role in before}
        for data in after.values():
            parse(data)
        if before == after:
            live.stable()
            if any(baseline[role]["days"] != expected_days[role] for role in before):
                raise RetentionError("effective retention does not match the requested value")
            return {"changed": False, "values": baseline}
        # Different paths can reference the same inode; their intended content must agree.
        distinct = {}
        for role, item in snapshots.items():
            identity = id(item)
            if identity in distinct and distinct[identity][1] != after[role]:
                raise RetentionError("shared configuration inode has conflicting restore contents")
            distinct[identity] = (item, after[role])
        parent = live.source.parent.parent if live.source.parent.name == "config" else live.source.parent
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = parent / "backups" / ("inactive-retention-" + stamp + "-" + uuid.uuid4().hex[:8])
        backup.mkdir(parents=True, mode=0o700)
        for role, data in before.items():
            private_write(backup / (role + ".ini"), data)
        record = {"state": "prepared", "source": str(live.source), "runtime": live.runtime,
                  "image": live.info["image"], "before_hashes": {r: digest(d) for r, d in before.items()},
                  "before_values": baseline,
                  "after_hashes": {r: digest(d) for r, d in after.items()}}
        manifest = backup / "manifest.json"
        private_write(manifest, (json.dumps(record, indent=2) + "\n").encode())
        written = []
        try:
            live.idle()
            live.stable()
            for role, item in snapshots.items():
                current = live.views[role].stat()
                opened = os.fstat(item["stream"].fileno())
                if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
                    raise RetentionError("configuration pathname changed during synchronization")
            for item, new in distinct.values():
                item["stream"].seek(0)
                if item["stream"].read() != item["data"]:
                    raise RetentionError("configuration was concurrently modified")
            for item, new in distinct.values():
                written.append(item)
                rewrite(item["stream"], new)
            verified = live.validate(after)
            live.stable()
            for role, item in snapshots.items():
                current = live.views[role].stat()
                opened = os.fstat(item["stream"].fileno())
                if ((current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)
                        or live.views[role].read_bytes() != after[role]):
                    raise RetentionError("configuration pathname changed during synchronization")
            for role, actual in verified.items():
                if actual["days"] != expected_days[role]:
                    raise RetentionError("effective retention does not match the requested value")
                if not restore and any(actual[k] != baseline[role][k] for k in ("mail_days", "large_mail_days")):
                    raise RetentionError("message-retention policy unexpectedly changed")
            record["state"] = "verified"
            save_manifest(manifest, record)
        except BaseException:
            failures = []
            for item in reversed(written):
                try:
                    rewrite(item["stream"], item["data"])
                except OSError:
                    failures.append(True)
            record["state"] = "rollback_incomplete" if failures else "rolled_back"
            save_manifest(manifest, record)
            if failures:
                raise RetentionError(f"rollback incomplete; recover from {backup}")
            raise
    return {"changed": True, "backup": str(backup), "values": verified}


def configure(path, value=DEFAULT_DAYS, preserve=False):
    with lock_files({"config": path}) as snapshots:
        item = snapshots["config"]
        updated = patch_config(item["data"], value, preserve)
        if updated != item["data"]:
            try:
                rewrite(item["stream"], updated)
            except BaseException:
                rewrite(item["stream"], item["data"])
                raise
    return {"days": int(parse(updated)["params"].get(KEY, "90")), "changed": updated != item["data"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--container", default="chatmail", help="running local Chatmail container")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("audit", help="read effective policy and report configuration drift")
    update = commands.add_parser("set", help="back up and synchronize inactive-account retention")
    update.add_argument("--days", type=days, default=DEFAULT_DAYS)
    rollback = commands.add_parser("rollback", help="restore a verified update's configuration backup")
    rollback.add_argument("--backup", required=True, type=Path)
    local = commands.add_parser("configure", help="prepare an installer configuration before startup")
    local.add_argument("--config", required=True, type=Path)
    local.add_argument("--days", type=days, default=DEFAULT_DAYS)
    local.add_argument("--preserve-existing", action="store_true")
    args = parser.parse_args()
    try:
        if args.command == "configure":
            result = configure(args.config, args.days, args.preserve_existing)
        else:
            if os.geteuid() != 0:
                raise RetentionError("run live maintenance as root on the Docker host")
            live = Live(args.container)
            if args.command == "audit":
                result = audit(live)
            else:
                result = apply(live, args.days) if args.command == "set" else apply(live, restore=args.backup)
        print(json.dumps(result, indent=2))
        return 2 if args.command == "audit" and not result["synchronized"] else 0
    except (RetentionError, OSError, ValueError, KeyError) as exc:
        message = str(exc) if isinstance(exc, RetentionError) else type(exc).__name__
        print("ERROR: " + message, file=sys.stderr)
        return 1


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    sys.exit(main())
