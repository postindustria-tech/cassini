#!/usr/bin/env bash
# Create the IAM user the cassini fleet uses on AWS, and its permissions.
#
# Run it once, with an admin profile, from the account that pays:
#
#     ADMIN_PROFILE=<admin-profile> scripts/aws-fleet-iam.sh            # dry run: prints the plan and the policy
#     ADMIN_PROFILE=<admin-profile> APPLY=1 scripts/aws-fleet-iam.sh    # creates or updates
#
# What it creates (cassini-9rx5, docs/architecture/fleet.md):
#
#   IAM user      cassini-fleet, tagged owner=<OWNER> and project=cassini-fleet
#   IAM policy    cassini-fleet-ec2 (managed, same tags), attached to the user
#   access key    one, written to the local AWS profile `cassini-fleet`; never printed
#
# The policy is the AWS counterpart of a fleet-only Hetzner project. The user
# can create EC2 resources only when they carry project=cassini-fleet, can
# change or delete only resources that already carry it, and can act only in
# ALLOWED_REGIONS. A leaked key cannot reach anything else in the account.
#
# For billing, activate the tags as cost allocation tags once they have
# appeared on a resource (AWS needs up to 24 hours to see them):
#
#     aws ce update-cost-allocation-tags-status --profile <admin-profile> \
#       --cost-allocation-tags-status TagKey=project,Status=Active TagKey=owner,Status=Active

set -euo pipefail

ADMIN_PROFILE="${ADMIN_PROFILE:?set ADMIN_PROFILE to an admin profile name}"
APPLY="${APPLY:-0}"
USER_NAME="${USER_NAME:-cassini-fleet}"
POLICY_NAME="${POLICY_NAME:-cassini-fleet-ec2}"
FLEET_PROFILE="${FLEET_PROFILE:-cassini-fleet}"
OWNER="${OWNER:-constantine.mirin}"
PROJECT="${PROJECT:-cassini-fleet}"
# Tag keys. Change these to your organization's standard keys if it has them.
OWNER_KEY="${OWNER_KEY:-owner}"
PROJECT_KEY="${PROJECT_KEY:-project}"
# Space-separated. The first is the fleet profile's default region.
ALLOWED_REGIONS="${ALLOWED_REGIONS:-eu-central-1}"

aws_admin() { aws --profile "$ADMIN_PROFILE" "$@"; }

ACCOUNT="$(aws_admin sts get-caller-identity --query Account --output text)"
DEFAULT_REGION="${ALLOWED_REGIONS%% *}"
REGIONS_JSON="$(printf '%s\n' $ALLOWED_REGIONS | python3 -c 'import json,sys; print(json.dumps([l.strip() for l in sys.stdin if l.strip()]))')"
EC2="arn:aws:ec2:*:${ACCOUNT}"
TAG_ON_CREATE="{\"StringEquals\": {\"aws:RequestTag/${PROJECT_KEY}\": \"${PROJECT}\"}}"
TAGGED="{\"StringEquals\": {\"aws:ResourceTag/${PROJECT_KEY}\": \"${PROJECT}\"}}"
# Canonical's AWS account, the owner of the official Ubuntu images.
CANONICAL_OWNER="099720109477"

POLICY="$(cat <<EOF
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "OnlyAllowedRegions",
      "Effect": "Deny",
      "NotAction": ["iam:CreateServiceLinkedRole", "pricing:*", "sts:GetCallerIdentity"],
      "Resource": "*",
      "Condition": {"StringNotEquals": {"aws:RequestedRegion": ${REGIONS_JSON}}}
    },
    {
      "Sid": "ReadOnly",
      "Effect": "Allow",
      "Action": ["ec2:Describe*", "ec2:GetLaunchTemplateData", "pricing:GetProducts", "sts:GetCallerIdentity"],
      "Resource": "*"
    },
    {
      "Sid": "UbuntuImageLookup",
      "Effect": "Allow",
      "Action": ["ssm:GetParameter", "ssm:GetParameters"],
      "Resource": "arn:aws:ssm:*::parameter/aws/service/canonical/*"
    },
    {
      "Sid": "LaunchOnlyTaggedInstancesAndVolumes",
      "Effect": "Allow",
      "Action": ["ec2:RunInstances", "ec2:CreateFleet"],
      "Resource": ["${EC2}:instance/*", "${EC2}:volume/*", "${EC2}:fleet/*"],
      "Condition": ${TAG_ON_CREATE}
    },
    {
      "Sid": "LaunchUsingSharedNetwork",
      "Effect": "Allow",
      "Action": ["ec2:RunInstances", "ec2:CreateFleet"],
      "Resource": [
        "${EC2}:subnet/*", "${EC2}:network-interface/*", "${EC2}:security-group/*",
        "${EC2}:launch-template/*", "${EC2}:spot-instances-request/*", "${EC2}:placement-group/*"
      ]
    },
    {
      "Sid": "LaunchFromUbuntuOrAmazonImagesOnly",
      "Effect": "Allow",
      "Action": ["ec2:RunInstances", "ec2:CreateFleet"],
      "Resource": ["arn:aws:ec2:*::image/*", "arn:aws:ec2:*::snapshot/*"],
      "Condition": {"StringEquals": {"ec2:Owner": ["${CANONICAL_OWNER}", "amazon"]}}
    },
    {
      "Sid": "LaunchFromFleetImagesOnly",
      "Effect": "Allow",
      "Action": ["ec2:RunInstances", "ec2:CreateFleet"],
      "Resource": ["arn:aws:ec2:*::image/*", "arn:aws:ec2:*::snapshot/*"],
      "Condition": ${TAGGED}
    },
    {
      "Sid": "CreateTaggedSecurityGroupsTemplatesAndImages",
      "Effect": "Allow",
      "Action": ["ec2:CreateSecurityGroup", "ec2:CreateLaunchTemplate", "ec2:CreateImage", "ec2:CreateSnapshot", "ec2:CreateSnapshots"],
      "Resource": [
        "${EC2}:security-group/*", "${EC2}:launch-template/*", "arn:aws:ec2:*::image/*", "arn:aws:ec2:*::snapshot/*"
      ],
      "Condition": ${TAG_ON_CREATE}
    },
    {
      "Sid": "CreateSecurityGroupsInExistingVpcs",
      "Effect": "Allow",
      "Action": "ec2:CreateSecurityGroup",
      "Resource": "${EC2}:vpc/*"
    },
    {
      "Sid": "ImageOnlyFleetInstancesAndVolumes",
      "Effect": "Allow",
      "Action": ["ec2:CreateImage", "ec2:CreateSnapshots", "ec2:CreateSnapshot"],
      "Resource": ["${EC2}:instance/*", "${EC2}:volume/*"],
      "Condition": ${TAGGED}
    },
    {
      "Sid": "TagWhileCreating",
      "Effect": "Allow",
      "Action": "ec2:CreateTags",
      "Resource": "*",
      "Condition": {"StringEquals": {"ec2:CreateAction": [
        "RunInstances", "CreateFleet", "CreateSecurityGroup", "CreateLaunchTemplate",
        "CreateImage", "CreateSnapshot", "CreateSnapshots"
      ]}}
    },
    {
      "Sid": "ChangeOnlyFleetResources",
      "Effect": "Allow",
      "Action": [
        "ec2:CreateTags", "ec2:DeleteTags",
        "ec2:TerminateInstances", "ec2:StopInstances", "ec2:StartInstances", "ec2:RebootInstances",
        "ec2:ModifyInstanceAttribute", "ec2:ModifyVolume",
        "ec2:AuthorizeSecurityGroupIngress", "ec2:AuthorizeSecurityGroupEgress",
        "ec2:RevokeSecurityGroupIngress", "ec2:RevokeSecurityGroupEgress", "ec2:DeleteSecurityGroup",
        "ec2:CreateLaunchTemplateVersion", "ec2:ModifyLaunchTemplate", "ec2:DeleteLaunchTemplate",
        "ec2:DeleteLaunchTemplateVersions", "ec2:DeleteFleets",
        "ec2:DeregisterImage", "ec2:DeleteSnapshot"
      ],
      "Resource": "*",
      "Condition": ${TAGGED}
    },
    {
      "Sid": "KeepTheProjectTag",
      "Effect": "Deny",
      "Action": ["ec2:DeleteTags", "ec2:CreateTags"],
      "Resource": "*",
      "Condition": {
        "ForAnyValue:StringEquals": {"aws:TagKeys": ["${PROJECT_KEY}"]},
        "Null": {"ec2:CreateAction": "true"}
      }
    },
    {
      "Sid": "SpotAndFleetServiceRoles",
      "Effect": "Allow",
      "Action": "iam:CreateServiceLinkedRole",
      "Resource": "*",
      "Condition": {"StringEquals": {"iam:AWSServiceName": ["spot.amazonaws.com", "ec2fleet.amazonaws.com"]}}
    }
  ]
}
EOF
)"

TAGS=(Key="$OWNER_KEY",Value="$OWNER" Key="$PROJECT_KEY",Value="$PROJECT")
POLICY_ARN="arn:aws:iam::${ACCOUNT}:policy/${POLICY_NAME}"

echo "account          : $ACCOUNT (via profile $ADMIN_PROFILE)"
echo "user             : $USER_NAME, tags ${OWNER_KEY}=${OWNER} ${PROJECT_KEY}=${PROJECT}"
echo "policy           : $POLICY_ARN, regions $ALLOWED_REGIONS"
echo "local profile    : $FLEET_PROFILE (default region $DEFAULT_REGION)"
echo "policy checks    : $(printf '%s' "$POLICY" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(len(d["Statement"]), "statements, valid JSON")')"

if [ "$APPLY" != "1" ]; then
  printf '%s\n' "$POLICY"
  echo
  echo "dry run: nothing created. Re-run with APPLY=1 to create or update."
  exit 0
fi

# AWS's own policy linter, before anything changes. Errors stop the script.
findings="$(aws_admin accessanalyzer validate-policy --policy-type IDENTITY_POLICY \
  --policy-document "$POLICY" --query 'findings[].[findingType,issueCode,findingDetails]' --output text)"
if printf '%s' "$findings" | grep -q '^ERROR'; then
  printf 'policy validation failed:\n%s\n' "$findings" >&2
  exit 1
fi
[ -n "$findings" ] && printf 'policy validation notes (not errors):\n%s\n' "$findings"

if aws_admin iam get-user --user-name "$USER_NAME" >/dev/null 2>&1; then
  echo "user exists; updating its tags"
  aws_admin iam tag-user --user-name "$USER_NAME" --tags "${TAGS[@]}"
else
  aws_admin iam create-user --user-name "$USER_NAME" --tags "${TAGS[@]}" >/dev/null
  echo "user created"
fi

if aws_admin iam get-policy --policy-arn "$POLICY_ARN" >/dev/null 2>&1; then
  # A managed policy keeps at most five versions; drop the oldest non-default one first.
  versions="$(aws_admin iam list-policy-versions --policy-arn "$POLICY_ARN" \
    --query 'Versions[?IsDefaultVersion==`false`].VersionId' --output text)"
  if [ "$(printf '%s\n' $versions | grep -c .)" -ge 4 ]; then
    oldest="$(printf '%s\n' $versions | sort -V | head -1)"
    aws_admin iam delete-policy-version --policy-arn "$POLICY_ARN" --version-id "$oldest"
  fi
  aws_admin iam create-policy-version --policy-arn "$POLICY_ARN" --policy-document "$POLICY" --set-as-default >/dev/null
  echo "policy updated to a new default version"
else
  aws_admin iam create-policy --policy-name "$POLICY_NAME" --policy-document "$POLICY" \
    --description "cassini fleet: EC2 limited to resources tagged ${PROJECT_KEY}=${PROJECT}" --tags "${TAGS[@]}" >/dev/null
  echo "policy created"
fi
aws_admin iam attach-user-policy --user-name "$USER_NAME" --policy-arn "$POLICY_ARN"
echo "policy attached"

existing_keys="$(aws_admin iam list-access-keys --user-name "$USER_NAME" --query 'length(AccessKeyMetadata)' --output text)"
if [ "$existing_keys" = "0" ]; then
  read -r key_id key_secret < <(aws_admin iam create-access-key --user-name "$USER_NAME" \
    --query 'AccessKey.[AccessKeyId,SecretAccessKey]' --output text)
  aws configure set aws_access_key_id "$key_id" --profile "$FLEET_PROFILE"
  aws configure set aws_secret_access_key "$key_secret" --profile "$FLEET_PROFILE"
  aws configure set region "$DEFAULT_REGION" --profile "$FLEET_PROFILE"
  unset key_secret
  echo "access key ${key_id} written to local profile ${FLEET_PROFILE} (secret not printed)"
else
  echo "user already has ${existing_keys} access key(s); none created. Profile ${FLEET_PROFILE} is left as it is."
fi

echo "check: $(aws --profile "$FLEET_PROFILE" sts get-caller-identity --query Arn --output text 2>&1 || true)"
echo "(a brand-new key can take a few seconds to work; re-run the check if it says the token is invalid)"
