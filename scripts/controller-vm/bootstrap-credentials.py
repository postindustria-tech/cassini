#!/usr/bin/env python3
"""Run on the old controller: mint a fleet-SSM-only VM identity, never print keys.

Output is a private RAM directory for transfer to the guest, removed afterwards.
The host administrator's credentials are never copied. Existing IAM keys are
refused if the transfer bundle is absent, rather than silently making more.
"""

import json
import os
import pathlib

import boto3

name = "cassini-controller-vm"
root = pathlib.Path("/dev/shm/cassini-controller-bootstrap")
root.mkdir(mode=0o700, exist_ok=True)
session = boto3.Session(region_name="us-east-1")
iam = session.client("iam")
account = session.client("sts").get_caller_identity()["Account"]
try:
    iam.get_user(UserName=name)
except iam.exceptions.NoSuchEntityException:
    iam.create_user(UserName=name, Tags=[{"Key": "Project", "Value": "cassini"}])
parameters = [
    f"arn:aws:ssm:us-east-1:{account}:parameter/example/cassini-fleet/{key}"
    for key in ("aws-credentials", "hcloud-token", "tailscale-authkey", "ssh-private-key")
]
key = session.client("kms").describe_key(KeyId="alias/aws/ssm")["KeyMetadata"]["Arn"]
policy = {
    "Version": "2012-10-17",
    "Statement": [
        {
            "Effect": "Allow",
            "Action": "ssm:GetParameter",
            "Resource": parameters,
            "Condition": {"IpAddress": {"aws:SourceIp": "192.0.2.10/32"}},
        },
        {
            "Effect": "Allow",
            "Action": "kms:Decrypt",
            "Resource": key,
            "Condition": {
                "StringEquals": {
                    "kms:ViaService": "ssm.us-east-1.amazonaws.com",
                    "kms:EncryptionContext:PARAMETER_ARN": parameters,
                },
                "IpAddress": {"aws:SourceIp": "192.0.2.10/32"},
            },
        },
    ],
}
iam.put_user_policy(UserName=name, PolicyName="ReadOnlyCassiniParameters", PolicyDocument=json.dumps(policy))
destination = root / "credentials"
if not destination.exists():
    if iam.list_access_keys(UserName=name)["AccessKeyMetadata"]:
        raise SystemExit("IAM identity already has keys; inspect the prior transfer rather than minting another")
    value = iam.create_access_key(UserName=name)["AccessKey"]
    fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(
            f"[default]\naws_access_key_id = {value['AccessKeyId']}\n"
            f"aws_secret_access_key = {value['SecretAccessKey']}\n"
        )
ssm = session.client("ssm")
destination = root / "tailscale-authkey"
fd = os.open(destination, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
with os.fdopen(fd, "w") as stream:
    stream.write(
        ssm.get_parameter(Name="/example/cassini-fleet/tailscale-authkey", WithDecryption=True)["Parameter"]["Value"]
    )
(root / "fleet.toml").write_text(
    pathlib.Path("/root/.config/cassini/fleet.toml")
    .read_text()
    .replace("/root/fleet-archive", "/home/cassini/fleet-archive")
)
(root / "policy.json").write_text(json.dumps(policy, indent=2))
print("Prepared scoped VM credentials and admission key in RAM; no administrator key copied")
