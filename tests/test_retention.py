import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import account_retention as retention


ROOT = Path(__file__).resolve().parents[1]
CONFIG = ("# operator comment\n[params]\nmail_domain = chat.example.org\n"
          "privacy_postal = First line with 100% unchanged text\n    Second line\n"
          "delete_mails_after = 20\ndelete_large_after = 7\n")


def configuration(value=90):
    return (CONFIG + f"{retention.KEY} = {value}\n").encode()


class FakeLive:
    def __init__(self, root, stale=True):
        self.container = "chatmail-test"
        self.info = {"image": "sha256:fixture"}
        self.source = root / "config/chatmail.ini"
        self.source.parent.mkdir()
        self.source.write_bytes(configuration())
        mounted = root / "mounted.ini"
        os.link(self.source, mounted)
        if stale:
            replacement = root / "replacement.ini"
            replacement.write_bytes(configuration() + b"# host-only comment\n")
            os.replace(replacement, self.source)
        runtime = root / "runtime.ini"
        runtime.write_bytes(configuration() + b"# generated configuration\n")
        self.views = {"persistent": self.source, "mounted": mounted, "runtime": runtime}
        self.mounted = "/etc/chatmail/chatmail.ini"
        self.runtime = "/usr/local/lib/chatmaild/chatmail.ini"
        self.busy = False
        self.invalid_after_write = False
        self.wrong_value = False

    def idle(self):
        if self.busy:
            raise retention.RetentionError("expiration is active")

    def stable(self):
        pass

    def validate(self, documents):
        if self.invalid_after_write and any(b" = 365\n" in data for data in documents.values()):
            raise retention.RetentionError("installed parser failed")
        for role in ("mounted", "runtime"):
            if self.views[role].read_bytes() != documents[role]:
                raise retention.RetentionError("container still sees an older file")
        result = {}
        for role, data in documents.items():
            params = retention.parse(data)["params"]
            result[role] = {"days": int(params.get(retention.KEY, "90")),
                            "mail_days": params["delete_mails_after"],
                            "large_mail_days": params["delete_large_after"]}
            if self.wrong_value and result[role]["days"] == 365:
                result[role]["days"] = 90
        return result


class ConfigurationTests(unittest.TestCase):
    def test_default_and_override_are_explicit_in_params(self):
        for value in (365, 730):
            updated = retention.patch_config(CONFIG.encode(), value)
            self.assertEqual(retention.parse(updated)["params"][retention.KEY], str(value))
            self.assertIn(b"    Second line\n", updated)
            self.assertEqual(updated.count((retention.KEY + " =").encode()), 1)

    def test_existing_operator_value_can_be_preserved(self):
        data = configuration(730)
        self.assertEqual(retention.patch_config(data, 365, preserve=True), data)
        self.assertEqual(retention.parse(retention.patch_config(data, 365))["params"][retention.KEY], "365")

    def test_idempotent_and_other_sections_unchanged(self):
        data = configuration() + b"[other]\ndelete_inactive_users_after = 42\n"
        once = retention.patch_config(data, 365)
        self.assertEqual(retention.patch_config(once, 365), once)
        self.assertEqual(retention.parse(once)["other"][retention.KEY], "42")

    def test_crlf_and_missing_final_newline(self):
        data = b"[params]\r\nmail_domain = chat.example.org"
        result = retention.patch_config(data, 365)
        self.assertIn(b"delete_inactive_users_after = 365\r\n", result)
        self.assertNotIn(b"\n", result.replace(b"\r\n", b""))

    def test_invalid_days(self):
        for value in ("0", "-1", "1.5", "", "01", "1e3", "1000000000", "365\n"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                retention.days(value)

    def test_invalid_ini_is_rejected_without_leaking_contents(self):
        for data in (b"[other]\nsecret = confidential\n", configuration() + configuration(),
                     CONFIG.encode() + b"delete_inactive_users_after = 1\ndelete_inactive_users_after = 2\n",
                     CONFIG.encode() + b"Delete_Inactive_Users_After = 10\n"):
            with self.subTest(data=data), self.assertRaises(retention.RetentionError) as error:
                retention.patch_config(data, 365)
            self.assertNotIn("confidential", str(error.exception))

    def test_local_configuration_keeps_inode_owner_and_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "chatmail.ini"
            path.write_bytes(configuration())
            path.chmod(0o640)
            previous = path.stat()
            result = retention.configure(path)
            self.assertTrue(result["changed"])
            self.assertEqual(result["days"], 365)
            current = path.stat()
            self.assertEqual((current.st_ino, current.st_uid, current.st_gid, stat.S_IMODE(current.st_mode)),
                             (previous.st_ino, previous.st_uid, previous.st_gid, 0o640))
            self.assertFalse(retention.configure(path)["changed"])

    def test_local_configuration_refuses_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.ini"
            path.write_bytes(configuration())
            link = Path(tmp) / "link.ini"
            link.symlink_to(path)
            with self.assertRaises(OSError):
                retention.configure(link)
            self.assertEqual(path.read_bytes(), configuration())

    def test_native_parser_errors_do_not_expose_configuration_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            package = Path(tmp) / "chatmaild"
            package.mkdir()
            (package / "__init__.py").touch()
            (package / "config.py").write_text("def read_config(path):\n    raise ValueError('private-configuration-value')\n")
            env = os.environ.copy()
            env["PYTHONPATH"] = tmp
            result = subprocess.run([sys.executable, "-c", retention.VALIDATE], env=env,
                                    input=json.dumps({"documents": {"persistent": "eA=="}, "actual": {}}),
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(json.loads(result.stdout), {"ok": False, "error": "ValueError"})
            self.assertNotIn("private-configuration-value", result.stdout + result.stderr)


class SynchronizationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.live = FakeLive(self.root)

    def contents(self):
        return {role: path.read_bytes() for role, path in self.live.views.items()}

    def test_audit_detects_drift_without_modifying_files(self):
        self.live.source.write_bytes(configuration(365))
        before = self.contents()
        result = retention.audit(self.live)
        self.assertFalse(result["synchronized"])
        self.assertEqual(result["values"]["runtime"]["days"], 90)
        self.assertEqual(self.contents(), before)
        self.assertFalse((self.root / "backups").exists())

    def test_stale_bind_mount_and_runtime_are_all_updated_and_backed_up(self):
        self.assertNotEqual(self.live.source.stat().st_ino, self.live.views["mounted"].stat().st_ino)
        before = self.contents()
        metadata = {}
        for role, path in self.live.views.items():
            path.chmod(0o640)
            s = path.stat()
            metadata[role] = (s.st_ino, s.st_uid, s.st_gid, stat.S_IMODE(s.st_mode))
        result = retention.apply(self.live)
        self.assertTrue(result["changed"])
        self.assertTrue(retention.audit(self.live)["synchronized"])
        for role, path in self.live.views.items():
            self.assertEqual(result["values"][role]["days"], 365)
            s = path.stat()
            self.assertEqual((s.st_ino, s.st_uid, s.st_gid, stat.S_IMODE(s.st_mode)), metadata[role])
            saved = Path(result["backup"]) / (role + ".ini")
            self.assertEqual(saved.read_bytes(), before[role])
            self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(Path(result["backup"]).stat().st_mode), 0o700)
        self.assertEqual(json.loads((Path(result["backup"]) / "manifest.json").read_text())["state"], "verified")
        self.assertFalse(retention.apply(self.live)["changed"])
        self.assertEqual(len(list((self.root / "backups").iterdir())), 1)

    def test_shared_bind_inode_is_locked_and_written_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            live = FakeLive(Path(tmp), stale=False)
            with patch.object(retention, "rewrite", wraps=retention.rewrite) as write:
                result = retention.apply(live)
            self.assertTrue(result["changed"])
            # Two unique config inodes plus the manifest.
            self.assertEqual(write.call_count, 3)

    def test_parser_failure_restores_all_views(self):
        before = self.contents()
        self.live.invalid_after_write = True
        with self.assertRaises(retention.RetentionError):
            retention.apply(self.live)
        self.assertEqual(self.contents(), before)
        manifest = next((self.root / "backups").glob("*/manifest.json"))
        self.assertEqual(json.loads(manifest.read_text())["state"], "rolled_back")

    def test_effective_wrong_value_is_detected_and_rolled_back(self):
        before = self.contents()
        self.live.wrong_value = True
        with self.assertRaises(retention.RetentionError):
            retention.apply(self.live)
        self.assertEqual(self.contents(), before)

    def test_noop_still_requires_effective_policy_to_match(self):
        retention.apply(self.live)
        self.live.wrong_value = True
        before = self.contents()
        with self.assertRaises(retention.RetentionError):
            retention.apply(self.live)
        self.assertEqual(self.contents(), before)

    def test_locked_configuration_is_refused_without_changes(self):
        before = self.contents()
        with retention.lock_files({"persistent": self.live.source}):
            with self.assertRaises(retention.RetentionError):
                retention.apply(self.live)
        self.assertEqual(self.contents(), before)

    def test_partial_write_failure_rolls_back_previously_written_files(self):
        before = self.contents()
        actual = retention.rewrite
        calls = 0

        def write(stream, data):
            nonlocal calls
            calls += 1
            if calls == 2:
                actual(stream, data[:20])
                raise OSError("simulated disk failure")
            return actual(stream, data)

        with patch.object(retention, "rewrite", side_effect=write), self.assertRaises(OSError):
            retention.apply(self.live)
        self.assertEqual(self.contents(), before)

    def test_busy_expiration_is_refused_before_backup_or_write(self):
        self.live.busy = True
        before = self.contents()
        with self.assertRaises(retention.RetentionError):
            retention.apply(self.live)
        self.assertEqual(self.contents(), before)
        self.assertFalse((self.root / "backups").exists())

    def test_readonly_mount_can_be_audited_but_not_updated(self):
        self.live.writable = False
        before = self.contents()
        self.assertTrue(retention.audit(self.live)["synchronized"])
        with self.assertRaises(retention.RetentionError):
            retention.apply(self.live)
        self.assertEqual(self.contents(), before)

    def test_atomic_path_replacement_during_verification_is_detected(self):
        validate = self.live.validate
        calls = 0

        def replace_path(documents):
            nonlocal calls
            calls += 1
            result = validate(documents)
            if calls == 2:
                replacement = self.root / "operator.ini"
                replacement.write_bytes(configuration(500))
                os.replace(replacement, self.live.source)
            return result

        self.live.validate = replace_path
        with self.assertRaises(retention.RetentionError):
            retention.apply(self.live)
        self.assertEqual(self.live.source.read_bytes(), configuration(500))
        self.assertEqual(retention.parse(self.live.views["mounted"].read_bytes())["params"][retention.KEY], "90")

    def test_concurrent_edit_is_not_overwritten_before_first_write(self):
        replacement = configuration(800)

        def changed():
            self.live.source.write_bytes(replacement)

        self.live.stable = changed
        with self.assertRaises(retention.RetentionError):
            retention.apply(self.live)
        self.assertEqual(self.live.source.read_bytes(), replacement)

    def test_verified_backup_can_be_restored(self):
        before = self.contents()
        result = retention.apply(self.live)
        restored = retention.apply(self.live, restore=Path(result["backup"]))
        self.assertTrue(restored["changed"])
        self.assertEqual(self.contents(), before)

    def test_rollback_refuses_later_operator_edits(self):
        result = retention.apply(self.live)
        self.live.source.write_bytes(configuration(500))
        before = self.contents()
        with self.assertRaises(retention.RetentionError):
            retention.apply(self.live, restore=Path(result["backup"]))
        self.assertEqual(self.contents(), before)

    def test_tampered_backup_is_refused(self):
        result = retention.apply(self.live)
        (Path(result["backup"]) / "runtime.ini").write_bytes(configuration(800))
        before = self.contents()
        with self.assertRaises(retention.RetentionError):
            retention.apply(self.live, restore=Path(result["backup"]))
        self.assertEqual(self.contents(), before)


class InstallerTests(unittest.TestCase):
    def test_invalid_days_fail_before_privileged_actions(self):
        for script in ("install.sh", "mock_install.sh"):
            for value in ("0", "-3", "1.5", "1000000000"):
                result = subprocess.run([str(ROOT / script), "--inactive-user-days", value],
                                        capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("must be an integer", result.stderr)

    def test_mock_forwards_cli_and_environment_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "mock_install.sh").write_bytes((ROOT / "mock_install.sh").read_bytes())
            (root / "mock_install.sh").chmod(0o755)
            stub = root / "install.sh"
            stub.write_text("#!/usr/bin/env python3\nimport json,sys\nprint(json.dumps(sys.argv[1:]))\n")
            stub.chmod(0o755)
            for extra, environment in ((["--inactive-user-days", "730"], {}),
                                       ([], {"INACTIVE_USER_DAYS": "730"})):
                env = os.environ.copy()
                env.pop("INACTIVE_USER_DAYS", None)
                env.update(environment)
                result = subprocess.run([str(root / "mock_install.sh"), "--ip", "192.168.1.2", *extra],
                                        env=env, capture_output=True, text=True, check=True)
                args = json.loads(result.stdout.splitlines()[-1])
                self.assertEqual(args[args.index("--inactive-user-days") + 1], "730")

    def generated(self, existing=None, explicit=False, value=365):
        # Run the real generation function with a Docker fixture, without installing
        # packages, changing the kernel, or starting services on the test machine.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config/chatmail.ini"
            config.parent.mkdir()
            if existing is not None:
                config.write_bytes(configuration(existing))
            tools = root / "bin"
            tools.mkdir()
            docker = tools / "docker"
            docker.write_text("#!/usr/bin/env python3\nfrom pathlib import Path\nimport os\n"
                              "Path(os.environ['TEST_CONFIG']).write_bytes(" + repr(configuration()) + ")\n")
            docker.chmod(0o755)
            source = (ROOT / "install.sh").read_text()
            function = re.search(r"(?ms)^generate_chatmail_config\(\) \{.*?^\}", source)[0]
            env = os.environ.copy()
            env.update({"PATH": str(tools) + os.pathsep + env["PATH"], "INSTALL_DIR": str(root),
                        "SCRIPT_DIR": str(ROOT), "TEST_CONFIG": str(config), "MAIL_DOMAIN": "chat.example.org",
                        "CHATMAIL_IMAGE": "fixture", "TLS_MODE": "acme", "DISABLE_IPV6": "false",
                        "ACME_EMAIL": "", "INACTIVE_USER_DAYS": str(value),
                        "INACTIVE_USER_DAYS_EXPLICIT": "x" if explicit else ""})
            command = "set -Eeuo pipefail\nlog() { :; }\ndie() { exit 1; }\n" + function + "\ngenerate_chatmail_config\n"
            subprocess.run(["bash", "-c", command], env=env, capture_output=True, text=True, check=True)
            return retention.parse(config.read_bytes())["params"][retention.KEY]

    def test_fresh_install_overrides_upstream_default_to_365(self):
        self.assertEqual(self.generated(), "365")

    def test_fresh_install_accepts_custom_days(self):
        self.assertEqual(self.generated(explicit=True, value=730), "730")

    def test_existing_explicit_policy_is_preserved_without_override(self):
        self.assertEqual(self.generated(existing=730), "730")

    def test_existing_policy_can_be_overridden_explicitly(self):
        self.assertEqual(self.generated(existing=90, explicit=True), "365")


if __name__ == "__main__":
    unittest.main()
