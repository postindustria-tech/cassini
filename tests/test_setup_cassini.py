"""Team setup uses fake AWS replies and an isolated local home."""

import configparser
import contextlib
import importlib.util
import io
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

EXAMPLES = Path(__file__).resolve().parents[1] / "docs/examples"
SPEC = importlib.util.spec_from_file_location("setup_cassini", EXAMPLES / "setup-cassini.py")
installer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(installer)


class SetupCassiniTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="cassini-onboard-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.home = self.root / "team-home"
        self.keygen = shutil.which("ssh-keygen")
        self.key_path = self.root / "fixture-key"
        subprocess.run([self.keygen, "-q", "-t", "ed25519", "-N", "", "-f", str(self.key_path)], check=True)
        self.private_key = self.key_path.read_text()
        self.supplied = self.root / "cassini.credentials"
        self.supplied.write_text("[cassini-secrets]\naws_access_key_id=FAKEACCESS\naws_secret_access_key=FAKESECRET\n")
        self.account = installer.ACCOUNT
        self.calls = []
        self.environments = []
        self.environment = {"PATH": os.environ["PATH"], "AWS_SECRET_ACCESS_KEY": "UNRELATED-AMBIENT-KEY"}
        self.real_run = installer.run
        self.addCleanup(patch.stopall)
        patch.object(
            installer.shutil, "which", side_effect=lambda name: "/fake/aws" if name == "aws" else self.keygen
        ).start()
        patch.object(installer, "run", side_effect=self.fake_run).start()

    def fake_run(self, argv, env):
        self.environments.append(dict(env))
        if argv[0] != "/fake/aws":
            return self.real_run(argv, env)
        self.calls.append(argv)
        credentials = configparser.RawConfigParser()
        credentials.read(env["AWS_SHARED_CREDENTIALS_FILE"])
        self.assertEqual(credentials.get("cassini-secrets", "aws_access_key_id"), "FAKEACCESS")
        self.assertFalse(credentials.has_section("cassini-fleet"))
        if "sts" in argv:
            config = configparser.RawConfigParser()
            config.read(env["AWS_CONFIG_FILE"])
            command = shlex.split(config.get("profile cassini-fleet", "credential_process"))
            self.assertEqual(command[0], "/fake/aws")
            self.assertIn("/example/cassini-fleet/aws-credentials", command)
            return json.dumps({"Account": self.account})
        self.assertIn("get-parameter", argv)
        self.assertIn("/example/cassini-fleet/ssh-private-key", argv)
        return json.dumps({"Parameter": {"Value": self.private_key}})

    def setup(self):
        installer.setup(self.supplied, EXAMPLES / "team-fleet.toml", self.home, self.environment)

    def test_existing_profiles_and_permanent_login_survive_private_install(self):
        self.supplied.chmod(0o644)
        (self.home / ".aws").mkdir(parents=True)
        original = "[other]\naws_secret_access_key=KEEP%THIS\n[cassini-fleet]\naws_secret_access_key=OLD-FLEET\n"
        (self.home / ".aws/credentials").write_text(original)
        (self.home / ".aws/config").write_text("[profile other]\nregion=eu-west-1\n")
        (self.home / ".ssh").mkdir()
        old_ssh = "Host worker-a-vm\n    HostName worker.example\n    User teammate\n"
        (self.home / ".ssh/config").write_text(old_ssh)
        self.setup()
        self.assertEqual(self.supplied.stat().st_mode & 0o777, 0o600)
        credentials = installer.read_ini(self.home / ".aws/credentials")
        self.assertEqual(credentials.get("other", "aws_secret_access_key"), "KEEP%THIS")
        self.assertFalse(credentials.has_section("cassini-fleet"))
        config = installer.read_ini(self.home / ".aws/config")
        self.assertEqual(config.get("profile other", "region"), "eu-west-1")
        self.assertTrue((self.home / ".ssh/config").read_text().endswith(old_ssh))
        self.assertEqual((self.home / ".ssh/cassini-fleet").read_text(), self.private_key)
        self.assertEqual(
            (self.home / ".ssh/cassini-controller.known_hosts").read_text(), installer.CONTROLLER_HOST_KEYS
        )
        self.assertEqual(
            (self.home / ".config/cassini/fleet.toml").read_text(), (EXAMPLES / "team-fleet.toml").read_text()
        )
        backup = next((self.home / ".aws").glob("credentials.pre-cassini-*"))
        self.assertEqual(backup.read_text(), original)
        for path in self.home.rglob("*"):
            if path.is_file():
                self.assertEqual(path.stat().st_mode & 0o777, 0o600, path)
        self.assertTrue(all("AWS_SECRET_ACCESS_KEY" not in env for env in self.environments))
        self.assertTrue(all(not Path(env["AWS_CONFIG_FILE"]).exists() for env in self.environments))

    def test_repeated_setup_keeps_one_ssh_prefix_and_refreshes_the_worker_key(self):
        self.setup()
        subprocess.run([self.keygen, "-q", "-t", "ed25519", "-N", "", "-f", str(self.root / "rotated")], check=True)
        self.private_key = (self.root / "rotated").read_text()
        self.setup()
        self.assertEqual((self.home / ".ssh/config").read_text().count("Host cassini-controller\n"), 1)
        self.assertEqual((self.home / ".ssh/cassini-fleet").read_text(), self.private_key)
        self.assertTrue(list((self.home / ".ssh").glob("cassini-fleet.pre-cassini-*")))

    def test_wrong_account_does_not_install_settings(self):
        self.account = "210987654321"
        with self.assertRaisesRegex(RuntimeError, "unexpected AWS account"):
            self.setup()
        self.assertFalse(self.home.exists())
        self.assertTrue(all(not Path(env["AWS_CONFIG_FILE"]).exists() for env in self.environments))

    def test_custom_aws_files_are_used_without_writing_default_profiles(self):
        credentials = self.root / "custom/credentials"
        config = self.root / "custom/config"
        self.environment.update(AWS_SHARED_CREDENTIALS_FILE=str(credentials), AWS_CONFIG_FILE=str(config))
        self.setup()
        self.assertTrue(credentials.exists())
        self.assertTrue(config.exists())
        self.assertFalse((self.home / ".aws").exists())

    def test_invalid_worker_key_does_not_install_settings(self):
        self.private_key = "not-a-private-key"
        with self.assertRaisesRegex(RuntimeError, "ssh-keygen failed"):
            self.setup()
        self.assertFalse(self.home.exists())

    def test_bad_credentials_file_is_reported_without_echoing_its_contents(self):
        self.supplied.write_text("SENSITIVE-MALFORMED-CONTENT")
        output = io.StringIO()
        with (
            patch("sys.argv", ["setup-cassini.py", str(self.supplied)]),
            patch.object(installer.Path, "home", return_value=self.home),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(output),
            self.assertRaises(SystemExit) as failure,
        ):
            installer.main()
        self.assertNotIn("SENSITIVE-MALFORMED-CONTENT", str(failure.exception) + output.getvalue())
        self.assertEqual(self.calls, [])
        self.assertFalse(self.home.exists())

    def test_command_error_does_not_echo_credential_process_stderr(self):
        reply = subprocess.CompletedProcess(["/fake/aws"], 1, "FAKESECRET", "FAKESECRET")
        with patch.object(installer.subprocess, "run", return_value=reply), self.assertRaises(RuntimeError) as failure:
            self.real_run(["/fake/aws", "sts", "get-caller-identity"], {})
        self.assertNotIn("FAKESECRET", str(failure.exception))

    def test_latest_release_uses_numeric_versions_and_skips_prereleases(self):
        tags = "\n".join(
            [
                "aaa refs/tags/v0.2.9",
                "bbb refs/tags/v0.2.10",
                "ccc refs/tags/v0.2.2",
                "ddd refs/tags/v0.3.0-rc.1",
                "eee refs/tags/nightly",
                "fff refs/tags/v0.2.10^{}",
            ]
        )
        with patch.object(installer, "run", return_value=tags) as remote:
            command = installer.latest_install_command()
        self.assertEqual(command[:5], ["uv", "tool", "install", "--force", "--from"])
        self.assertEqual(command[-2], "git+" + installer.REPOSITORY + "@v0.2.10")
        self.assertEqual(remote.call_args.args[0][:4], ["git", "ls-remote", "--tags", "--refs"])
        self.assertIn("BatchMode=yes", remote.call_args.args[1]["GIT_SSH_COMMAND"])
        with patch.object(installer, "run", return_value=tags + "\nggg refs/tags/v0.3.0"):
            self.assertTrue(installer.latest_install_command()[-2].endswith("@v0.3.0"))

    def test_missing_stable_tag_does_not_install_from_a_branch(self):
        with (
            patch.object(installer, "run", return_value="aaa refs/tags/v0.3.0-beta.1"),
            self.assertRaisesRegex(RuntimeError, "No stable Cassini release"),
        ):
            installer.latest_install_command()

    def test_printed_install_command_requires_no_credentials_or_local_setup(self):
        output = io.StringIO()
        with (
            patch("sys.argv", ["setup-cassini.py", "--install-command"]),
            patch.object(installer, "run", return_value="aaa refs/tags/v0.3.0"),
            patch.object(installer, "setup", side_effect=AssertionError("must not install settings")),
            contextlib.redirect_stdout(output),
        ):
            installer.main()
        self.assertIn("uv tool install --force --from", output.getvalue())
        self.assertIn("@v0.3.0", output.getvalue())
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
