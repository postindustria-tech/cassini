#!/usr/bin/env python3
"""Install the latest stable Cassini release and the supplied team settings."""

import argparse
import configparser
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path

ACCOUNT = "123456789012"
READER = "cassini-secrets"
FLEET = "cassini-fleet"
REPOSITORY = "https://github.com/postindustria-tech/cassini.git"

# Public controller host keys from the existing authenticated Tailscale peer-map pin.
# EXAMPLE PUBLIC KEYS ONLY: replace with authenticated keys from your controller.
CONTROLLER_HOST_KEYS = (
    "cassini-controller-tailscale ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABgQCjolL1+bdaI2hNWRRAGI6"
    "VIgD86AINJIRlnyABceum5JFTtaSiZaGovrH4Dlo+Oai/e2G9lU+sESvGP7Ntqc8hUFDs0Z9QxUAl2axkT8MlyMj"
    "tEVtURbia22oIfButyKQ1qZD4Oj2WZbkyMIkDE4DJ9OYiO7JDHD2PNrOOdH5o+0KR/27yqHIDQ0yTc+VmLnBkgUn"
    "7MLt+go3r+RMIaW8fIWJkU7oUkjGSd0LHC2+CYot+DvM7UfYT6318dPNHDJ5FvqsVsTXpaaLwxjoUwjH7d50FNuh"
    "/b9bwjLsFvQRLQ16k16vknGcxGJbWk+Di6xhjsfCbzt/TewQHeaZWTK2D/QGJeySPapwgArzuShvamDdaET++bo4"
    "3eupnN80pjWBWrFfaFAOhwh2r5pH/Mhf9J1Nj8CnPY/2ZJu9Q0Ex+ks9lV6HWldhV/Du4A31GglbErP72+y67h61"
    "5PP/Bhn/AjOyQ/AVfL5mne0O3S5ahA4EbOnAjYa0dbTTMMWk9Q2c=\ncassini-controller-tailscale ecdsa"
    "-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBIN1RRKpuz7pWWEOoQhpq"
    "uHM/gm8agmUT4z22Cmy7gY3nyFZVZLCJKYJ3LaVFWHukG8SrkwY0b1KnHpMKW6G/OU=\ncassini-controller-t"
    "ailscale ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFSyoUo/XztT2PX+dRlmrq0atE15tQePS4ABXsBvG0d"
    "3\n"
)


def read_ini(path):
    parser = configparser.RawConfigParser()
    if path.exists():
        parser.read_string(path.read_text())
    return parser


def ini_text(parser):
    stream = io.StringIO()
    parser.write(stream)
    return stream.getvalue()


def install_private(path, text):
    """Replace atomically, retaining a private copy of any different old file."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.exists():
        old = path.read_text()
        if old == text:
            path.chmod(0o600)
            return
        descriptor, _ = tempfile.mkstemp(prefix=path.name + ".pre-cassini-", dir=path.parent)
        with os.fdopen(descriptor, "w") as backup:
            backup.write(old)
    descriptor, temporary = tempfile.mkstemp(prefix=".cassini-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as output:
            output.write(text)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def run(argv, env):
    result = subprocess.run(argv, env=env, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f"{Path(argv[0]).name} failed; check the supplied credentials and connectivity")
    return result.stdout


def git_environment():
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes -o ConnectTimeout=10")
    return env


def latest_install_command():
    """Resolve the greatest stable vMAJOR.MINOR.PATCH tag from the remote."""
    output = run(["git", "ls-remote", "--tags", "--refs", REPOSITORY], git_environment())
    releases = []
    for line in output.splitlines():
        fields = line.split()
        if len(fields) != 2:
            continue
        match = re.fullmatch(r"refs/tags/(v(\d+)\.(\d+)\.(\d+))", fields[1])
        if match:
            releases.append((tuple(map(int, match.groups()[1:])), match.group(1)))
    if not releases:
        raise RuntimeError("No stable Cassini release tag was found")
    tag = max(releases)[1]
    return ["uv", "tool", "install", "--force", "--from", f"git+{REPOSITORY}@{tag}", "cassini"]


def setup(credentials_file, template, home, environment=None):
    environment = dict(os.environ if environment is None else environment)
    aws = shutil.which("aws")
    keygen = shutil.which("ssh-keygen")
    if not aws or not keygen:
        raise RuntimeError("Install AWS CLI v2 and OpenSSH, then run setup again")
    credentials_file.chmod(0o600)
    supplied = read_ini(credentials_file)
    values = {name: supplied.get(READER, name) for name in ("aws_access_key_id", "aws_secret_access_key")}
    if any(not value or "\n" in value or "\r" in value for value in values.values()):
        raise RuntimeError("The supplied credentials file is invalid")
    fleet_text = template.read_text()
    credentials_path = Path(environment.get("AWS_SHARED_CREDENTIALS_FILE", home / ".aws/credentials")).expanduser()
    config_path = Path(environment.get("AWS_CONFIG_FILE", home / ".aws/config")).expanduser()
    credentials = read_ini(credentials_path)
    config = read_ini(config_path)
    for profile in (READER, FLEET):
        credentials.remove_section(profile)
        config.remove_section("profile " + profile)
    credentials[READER] = values
    config["profile " + READER] = {"region": "us-east-1", "output": "json"}
    command = [
        aws,
        "--no-cli-pager",
        "--profile",
        READER,
        "--region",
        "us-east-1",
        "ssm",
        "get-parameter",
        "--name",
        "/example/cassini-fleet/aws-credentials",
        "--with-decryption",
        "--query",
        "Parameter.Value",
        "--output",
        "text",
    ]
    config["profile " + FLEET] = {"region": "eu-central-1", "credential_process": shlex.join(command)}
    # Validate in temporary profiles before changing any installed settings.
    with tempfile.TemporaryDirectory(prefix="cassini-setup-") as temporary:
        staged = Path(temporary)
        install_private(staged / "credentials", ini_text(credentials))
        install_private(staged / "config", ini_text(config))
        env = {name: value for name, value in environment.items() if not name.startswith("AWS_")}
        env.update(
            AWS_CONFIG_FILE=str(staged / "config"),
            AWS_SHARED_CREDENTIALS_FILE=str(staged / "credentials"),
            AWS_EC2_METADATA_DISABLED="true",
            AWS_PAGER="",
        )
        for profile in (READER, FLEET):
            identity = json.loads(
                run(
                    [aws, "--no-cli-pager", "--profile", profile, "sts", "get-caller-identity", "--output", "json"], env
                )
            )
            if identity["Account"] != ACCOUNT:
                raise RuntimeError(f"{profile} belongs to an unexpected AWS account")
        parameter = json.loads(
            run(
                [
                    aws,
                    "--no-cli-pager",
                    "--profile",
                    READER,
                    "--region",
                    "us-east-1",
                    "ssm",
                    "get-parameter",
                    "--name",
                    "/example/cassini-fleet/ssh-private-key",
                    "--with-decryption",
                    "--output",
                    "json",
                ],
                env,
            )
        )
        private_key = parameter["Parameter"]["Value"]
        install_private(staged / "key", private_key)
        public_key = run([keygen, "-y", "-P", "", "-f", str(staged / "key")], env)
    install_private(credentials_path, ini_text(credentials))
    install_private(config_path, ini_text(config))
    install_private(home / ".ssh/cassini-fleet", private_key)
    install_private(home / ".ssh/cassini-fleet.pub", public_key)
    install_private(home / ".ssh/cassini-controller.known_hosts", CONTROLLER_HOST_KEYS)
    install_private(home / ".config/cassini/fleet.toml", fleet_text)
    ssh_config = home / ".ssh/config"
    existing = ssh_config.read_text() if ssh_config.exists() else ""
    prefix = (
        f'Include "{home / ".ssh/cassini-fleet.conf"}"\n'
        "Host cassini-controller\n"
        "    HostName cassini-controller.tail1234.ts.net\n"
        "    User cassini\n"
        "    HostKeyAlias cassini-controller-tailscale\n"
        f'    UserKnownHostsFile "{home / ".ssh/cassini-controller.known_hosts"}"\n'
        "Host *\n\n"
    )
    if not existing.startswith(prefix):
        install_private(ssh_config, prefix + existing)


def main():
    directory = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("credentials", nargs="?", type=Path, default=directory / "cassini.credentials")
    parser.add_argument("--install-command", action="store_true", help="Print the uv command for the latest stable tag")
    args = parser.parse_args()
    try:
        if args.install_command:
            print(shlex.join(latest_install_command()))
            return
        if not shutil.which("git") or not shutil.which("uv"):
            raise RuntimeError("Install Git and uv, then run setup again")
        setup(args.credentials, directory / "team-fleet.toml", Path.home())
        command = latest_install_command()
        print("Installing Cassini from " + command[-2], flush=True)
        run(command, git_environment())
    except RuntimeError as error:
        raise SystemExit(str(error)) from None
    except Exception as error:
        raise SystemExit(f"Setup failed ({type(error).__name__}); check the supplied files") from None
    print("Cassini is configured. Run: cassini fleet status")


if __name__ == "__main__":
    main()
