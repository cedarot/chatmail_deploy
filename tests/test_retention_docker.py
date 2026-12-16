"""Real Docker file-mount regression, with a small installed-parser fixture.

This checks Linux mount/inode behavior, not a full Chatmail/mail delivery install.
CI opts in explicitly; normal unit tests require neither Docker nor root.
"""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import uuid

import account_retention as retention


@unittest.skipUnless(os.environ.get("CHATMAIL_RETENTION_DOCKER_TEST") == "1", "opt-in Docker mount test")
class DockerMountTests(unittest.TestCase):
    def test_replaced_bind_source_and_generated_copy(self):
        self.assertEqual(os.geteuid(), 0, "run the opt-in Docker mount test as root")
        name = "chatmail-retention-test-" + uuid.uuid4().hex[:12]

        def docker(*args, data=None):
            return subprocess.run(["docker", *args], input=data, capture_output=True,
                                  text=True, timeout=45, check=True).stdout

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "chatmail.ini"
            original = "[params]\nmail_domain = chat.example.org\ndelete_inactive_users_after = 90\n"
            source.write_text(original)
            source.chmod(0o640)
            docker("run", "-d", "--name", name, "--mount",
                   f"type=bind,src={source},dst=/etc/chatmail/chatmail.ini",
                   "-e", "PYTHONPATH=/fixture", "--entrypoint", "python3",
                   "python:3.14-slim", "-c", "import time; time.sleep(240)")
            try:
                # The fixture exposes the same parser and service-discovery contracts
                # as installed Chatmail, without running mail services or expiration.
                setup = r'''
from pathlib import Path
import shutil
root = Path('/usr/local/lib/chatmaild')
root.mkdir(parents=True)
shutil.copyfile('/etc/chatmail/chatmail.ini', root / 'chatmail.ini')
command = Path('/usr/local/bin/chatmail-expire')
command.write_text('#!/usr/local/bin/python3\n# Fixture only; never execute expiration.\n')
control = Path('/usr/local/bin/systemctl')
control.write_text("""#!/usr/local/bin/python3
import sys
if sys.argv[1] == 'show':
    print('{ path=/usr/local/bin/chatmail-expire ; argv[]=/usr/local/bin/chatmail-expire /usr/local/lib/chatmaild/chatmail.ini -v --remove ; }')
elif sys.argv[1] == 'is-active':
    print('inactive')
    sys.exit(3)
else:
    sys.exit(1)
""")
control.chmod(0o755)
package = Path('/fixture/chatmaild')
package.mkdir(parents=True)
(package / '__init__.py').touch()
(package / 'config.py').write_text("""import configparser
class Config:
    def __init__(self, path):
        p = configparser.ConfigParser()
        p.read(path)
        self.delete_inactive_users_after = int(p['params'].get('delete_inactive_users_after', '90'))
        self.delete_mails_after = p['params'].get('delete_mails_after', '20')
        self.delete_large_after = p['params'].get('delete_large_after', '7')
def read_config(path):
    return Config(path)
""")
'''
                docker("exec", "-i", name, "python3", "-", data=setup)
                replacement = source.with_name("replacement.ini")
                replacement.write_text(original.replace("= 90", "= 180"))
                os.replace(replacement, source)
                live = retention.Live(name)
                before = retention.audit(live)
                self.assertFalse(before["synchronized"])
                self.assertEqual(before["values"]["persistent"]["days"], 180)
                self.assertEqual(before["values"]["mounted"]["days"], 90)
                pid = live.info["pid"]
                updated = retention.apply(live)
                after = retention.audit(live)
                self.assertTrue(after["synchronized"])
                self.assertEqual({v["days"] for v in after["values"].values()}, {365})
                self.assertFalse(retention.apply(live)["changed"])
                self.assertEqual(int(docker("inspect", "--format", "{{.State.Pid}}", name)), pid)
                retention.apply(live, restore=Path(updated["backup"]))
                restored = retention.audit(live)
                self.assertEqual(restored["values"], before["values"])
                self.assertEqual(json.loads((Path(updated["backup"]) / "manifest.json").read_text())["state"], "verified")
            finally:
                docker("rm", "-f", name)


if __name__ == "__main__":
    unittest.main()
