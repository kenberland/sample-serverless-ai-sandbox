#!/usr/bin/env python3
# kiro-classification: public
"""Set up S3 Files infrastructure for persistent workspaces.

Creates: file system, mount targets, security group, and access point.
Outputs the CDK context values needed for deployment.

Usage:
    python scripts/setup-s3files.py --region us-east-1
"""
from __future__ import annotations

import argparse
import json
import sys
import time

import boto3


def main() -> None:
    parser = argparse.ArgumentParser(description="Set up S3 Files for persistent workspaces")
    parser.add_argument("--region", required=True, help="AWS region")
    parser.add_argument("--file-system-id", help="Reuse this existing S3 Files file system instead of creating one")
    parser.add_argument("--mount-target-sg-id", help="Reuse this existing NFS mount target security group instead of creating one")
    args = parser.parse_args()

    region = args.region
    s3files = boto3.client("s3files", region_name=region)
    cf = boto3.client("cloudformation", region_name=region)
    ec2 = boto3.client("ec2", region_name=region)

    # 1. Find the artifact bucket from StateStack
    print("Finding StateStack artifact bucket...")
    try:
        outputs = cf.describe_stacks(StackName="StateStack")["Stacks"][0]["Outputs"]
    except Exception:
        print("ERROR: StateStack not found. Run `npx cdk deploy StateStack` first.", file=sys.stderr)
        sys.exit(1)

    bucket_arn = None
    for out in outputs:
        val = out["OutputValue"]
        if val.startswith("arn:aws:s3:::"):
            bucket_arn = val
            break
        elif val.startswith("statestack-") and "artifact" in val.lower():
            bucket_arn = f"arn:aws:s3:::{val}"
            break

    if not bucket_arn:
        print("ERROR: Could not find artifact bucket in StateStack outputs.", file=sys.stderr)
        sys.exit(1)
    bucket_name = bucket_arn.replace("arn:aws:s3:::", "")
    print(f"  Bucket: {bucket_arn}")
    print("Enabling S3 bucket versioning...")
    s3c = boto3.client("s3", region_name=region)
    try:
        s3c.put_bucket_versioning(Bucket=bucket_name, VersioningConfiguration={"Status": "Enabled"})
        print("  Versioning enabled")
    except Exception as ve:
        print(f"  Versioning: {ve}")

    # 2. Find the VPC and subnets from NetworkStack
    print("Finding NetworkStack VPC and subnets...")
    try:
        net_outputs = cf.describe_stacks(StackName="NetworkStack")["Stacks"][0]["Outputs"]
    except Exception:
        print("ERROR: NetworkStack not found. Run `npx cdk deploy NetworkStack` first.", file=sys.stderr)
        sys.exit(1)

    vpc_id = None
    proxy_subnets = []
    connector_sg = None
    for out in net_outputs:
        key = out.get("OutputKey", "")
        val = out["OutputValue"]
        if "Egress" in key and val.startswith("vpc-"):
            vpc_id = val
        if "proxySubnet" in key.lower() or "EgressproxySubnet" in key:
            proxy_subnets.append(val)
        if "ProxyFleet" in key and "GroupId" in key:
            # Connector SG for NFS ingress rule
            pass  # We'll create our own SG

    if not vpc_id:
        print("ERROR: Could not find VPC in NetworkStack outputs.", file=sys.stderr)
        sys.exit(1)

    # Get proxy subnets from outputs
    for out in net_outputs:
        key = out.get("OutputKey", "")
        val = out["OutputValue"]
        if "proxySubnet" in key and val.startswith("subnet-"):
            if val not in proxy_subnets:
                proxy_subnets.append(val)
        elif "Subnet" in key and val.startswith("subnet-"):
            if val not in proxy_subnets:
                proxy_subnets.append(val)

    if not proxy_subnets:
        print("ERROR: Could not find subnets in NetworkStack outputs.", file=sys.stderr)
        sys.exit(1)
    print(f"  VPC: {vpc_id}")
    print(f"  Subnets: {proxy_subnets}")

    # 3. Find or create the connector security group (for NFS ingress)
    print("Finding connector security group...")
    # The connector SG is the one the MicroVMs use
    sgs = ec2.describe_security_groups(
        Filters=[{"Name": "vpc-id", "Values": [vpc_id]}, {"Name": "group-name", "Values": ["*connector*", "*Connector*"]}]
    )["SecurityGroups"]
    if not sgs:
        # Try broader search
        sgs = ec2.describe_security_groups(
            Filters=[{"Name": "vpc-id", "Values": [vpc_id]}]
        )["SecurityGroups"]
    connector_sg_id = sgs[0]["GroupId"] if sgs else None
    print(f"  Connector SG: {connector_sg_id or '(not found, using VPC default)'}")

    # 4. Create NFS security group
    if args.mount_target_sg_id:
        mt_sg_id = args.mount_target_sg_id
        print(f"Using existing NFS mount target security group: {mt_sg_id}")
    else:
        print("Creating NFS mount target security group...")
        try:
            sg_resp = ec2.create_security_group(
                GroupName=f"s3files-mount-targets-{int(time.time())}",
                Description="Allow NFS 2049 from connector SG for S3 Files",
                VpcId=vpc_id,
            )
            mt_sg_id = sg_resp["GroupId"]
            # Allow NFS from any source in the VPC (the connector SG may change)
            ec2.authorize_security_group_ingress(
                GroupId=mt_sg_id,
                IpPermissions=[{
                    "IpProtocol": "tcp",
                    "FromPort": 2049,
                    "ToPort": 2049,
                    "IpRanges": [{"CidrIp": "10.0.0.0/16", "Description": "NFS from VPC"}],
                }],
            )
            print(f"  Created SG: {mt_sg_id}")
        except Exception as e:
            print(f"  SG creation failed: {e}. Using first VPC SG.")
            mt_sg_id = connector_sg_id or sgs[0]["GroupId"]

    # 5. Create S3 Files service role
    # Policy from https://docs.aws.amazon.com/AmazonS3/latest/userguide/s3-files-prereq-policies.html
    # The bucket is SSE-KMS (StateStack ArtifactKey), so the role needs KMS via S3, which
    # AmazonS3FullAccess does not grant. The role is account-wide and shared across regions,
    # so each bucket gets its own inline policy.
    print("Creating S3 Files service role...")
    iam = boto3.client("iam")
    role_name = "S3FilesServiceRole"
    account = boto3.client("sts").get_caller_identity()["Account"]
    role_arn = f"arn:aws:iam::{account}:role/{role_name}"
    try:
        iam.create_role(
            RoleName=role_name,
            AssumeRolePolicyDocument=json.dumps({
                "Version": "2012-10-17",
                "Statement": [{"Effect": "Allow", "Principal": {"Service": "elasticfilesystem.amazonaws.com"}, "Action": "sts:AssumeRole"}],
            }),
            Description="S3 Files sync role",
        )
        print(f"  Created role: {role_name}")
    except iam.exceptions.EntityAlreadyExistsException:
        print(f"  Role exists: {role_name}")

    sync_policy_name = f"S3FilesSync-{bucket_name}"
    sync_policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "S3BucketPermissions",
                "Effect": "Allow",
                "Action": ["s3:ListBucket", "s3:ListBucketVersions"],
                "Resource": f"arn:aws:s3:::{bucket_name}",
                "Condition": {"StringEquals": {"aws:ResourceAccount": account}},
            },
            {
                "Sid": "S3ObjectPermissions",
                "Effect": "Allow",
                "Action": [
                    "s3:AbortMultipartUpload",
                    "s3:DeleteObject*",
                    "s3:GetObject*",
                    "s3:List*",
                    "s3:PutObject*",
                ],
                "Resource": f"arn:aws:s3:::{bucket_name}/*",
                "Condition": {"StringEquals": {"aws:ResourceAccount": account}},
            },
            {
                "Sid": "UseKmsKeyWithS3Files",
                "Effect": "Allow",
                "Action": [
                    "kms:GenerateDataKey",
                    "kms:Encrypt",
                    "kms:Decrypt",
                    "kms:ReEncryptFrom",
                    "kms:ReEncryptTo",
                ],
                "Condition": {
                    "StringLike": {
                        "kms:ViaService": f"s3.{region}.amazonaws.com",
                        "kms:EncryptionContext:aws:s3:arn": [
                            f"arn:aws:s3:::{bucket_name}",
                            f"arn:aws:s3:::{bucket_name}/*",
                        ],
                    }
                },
                "Resource": f"arn:aws:kms:{region}:{account}:*",
            },
            {
                "Sid": "EventBridgeManage",
                "Effect": "Allow",
                "Action": [
                    "events:DeleteRule",
                    "events:DisableRule",
                    "events:EnableRule",
                    "events:PutRule",
                    "events:PutTargets",
                    "events:RemoveTargets",
                ],
                "Condition": {"StringEquals": {"events:ManagedBy": "elasticfilesystem.amazonaws.com"}},
                "Resource": ["arn:aws:events:*:*:rule/DO-NOT-DELETE-S3-Files*"],
            },
            {
                "Sid": "EventBridgeRead",
                "Effect": "Allow",
                "Action": [
                    "events:DescribeRule",
                    "events:ListRuleNamesByTarget",
                    "events:ListRules",
                    "events:ListTargetsByRule",
                ],
                "Resource": ["arn:aws:events:*:*:rule/*"],
            },
        ],
    }
    iam.put_role_policy(
        RoleName=role_name,
        PolicyName=sync_policy_name,
        PolicyDocument=json.dumps(sync_policy),
    )
    print(f"  Put inline policy: {sync_policy_name}")

    full_access_arn = "arn:aws:iam::aws:policy/AmazonS3FullAccess"
    attached = iam.list_attached_role_policies(RoleName=role_name)["AttachedPolicies"]
    if any(p["PolicyArn"] == full_access_arn for p in attached):
        iam.detach_role_policy(RoleName=role_name, PolicyArn=full_access_arn)
        print("  Detached AmazonS3FullAccess")

    # IAM changes are eventually consistent; a file system created against a role whose
    # policy has not propagated goes straight to 'error'.
    print("  Waiting 15 s for IAM propagation...", flush=True)
    time.sleep(15)  # nosemgrep: arbitrary-sleep — IAM eventual consistency

    # 6. Create file system
    if args.file_system_id:
        fs_id = args.file_system_id
        print(f"Using existing S3 Files file system: {fs_id}")
    else:
        print("Creating S3 Files file system...")
        try:
            fs = s3files.create_file_system(
                bucket=bucket_arn,
                prefix="workspaces/",
                roleArn=role_arn,
                acceptBucketWarning=True,
            )
            fs_id = fs["fileSystemId"]
            print(f"  File system: {fs_id}")
        except Exception as e:
            if "already exists" in str(e).lower() or "FileSystemAlreadyExists" in str(e):
                # List existing
                existing = s3files.list_file_systems()
                fs_id = existing["fileSystems"][0]["fileSystemId"]
                print(f"  Existing file system: {fs_id}")
            else:
                raise

    # Wait for filesystem to be available
    print("  Waiting for file system...", flush=True)
    fs_status = None
    for _attempt in range(120):  # 10 min max
        fs_info = s3files.get_file_system(fileSystemId=fs_id)
        fs_status = fs_info.get("status")
        if fs_status == "available":
            break
        if fs_status == "error":
            print(f"ERROR: file system {fs_id} failed: {fs_info.get('statusMessage')}", file=sys.stderr)
            sys.exit(1)
        time.sleep(5)  # nosemgrep: arbitrary-sleep — polling loop by design
    if fs_status != "available":
        print(f"ERROR: file system {fs_id} still '{fs_status}' after 10 min", file=sys.stderr)
        sys.exit(1)
    print(f"  File system {fs_id} available", flush=True)

    # 7. Create mount targets
    print("Creating mount targets...")
    mt_ips = []
    for subnet_id in proxy_subnets[:2]:  # One per AZ, max 2
        try:
            mt = s3files.create_mount_target(
                fileSystemId=fs_id,
                subnetId=subnet_id,
                securityGroups=[mt_sg_id],
            )
            mt_id = mt["mountTargetId"]
            # Wait and get IP
            for _ in range(20):
                info = s3files.get_mount_target(mountTargetId=mt_id)
                ip = info.get("ipv4Address", "")
                if ip:
                    mt_ips.append(ip)
                    print(f"  {mt_id}: {ip} in {subnet_id}")
                    break
                time.sleep(3)  # nosemgrep: arbitrary-sleep — polling loop by design
        except Exception as e:
            if "already exists" in str(e).lower():
                # Get existing
                existing = s3files.list_mount_targets(fileSystemId=fs_id)
                for emt in existing.get("mountTargets", []):
                    info = s3files.get_mount_target(mountTargetId=emt["mountTargetId"])
                    ip = info.get("ipv4Address", "")
                    if ip and ip not in mt_ips:
                        mt_ips.append(ip)
                        print(f"  {emt['mountTargetId']}: {ip} (existing)")
                break
            else:
                print(f"  Mount target failed: {e}")

    # 8. Create access point
    print("Creating default access point...")
    try:
        ap = s3files.create_access_point(
            fileSystemId=fs_id,
            rootDirectory={"path": "/"},
            posixUser={"uid": 0, "gid": 0},
        )
        ap_id = ap["accessPointId"]
        print(f"  Access point: {ap_id}")
    except Exception as e:
        if "already exists" in str(e).lower():
            existing = s3files.list_access_points(fileSystemId=fs_id)
            ap_id = existing["accessPoints"][0]["accessPointId"]
            print(f"  Existing access point: {ap_id}")
        else:
            raise

    if connector_sg_id and mt_sg_id:
        print("Adding NFS egress rule to connector SG...")
        try:
            ec2.authorize_security_group_egress(GroupId=connector_sg_id, IpPermissions=[{"IpProtocol": "tcp", "FromPort": 2049, "ToPort": 2049, "UserIdGroupPairs": [{"GroupId": mt_sg_id}]}])
            print(f"  Added egress rule")
        except Exception as se:
            if "Duplicate" in str(se) or "already" in str(se).lower():
                print("  Egress rule exists")
            else:
                print(f"  WARNING: {se}")

    # Output
    mt_ips_str = ",".join(mt_ips)
    print("\n" + "=" * 60)
    print("S3 Files infrastructure created.")
    print("Re-deploy with:")
    print(f"  npx cdk deploy --all \\")
    print(f"    -c imageVersion=<version> \\")
    print(f"    -c proxyImageUri=<uri> \\")
    print(f"    -c s3filesFilesystemId={fs_id} \\")
    print(f"    -c s3filesAccessPointId={ap_id} \\")
    print(f"    -c s3filesMountTargetIps={mt_ips_str}")
    print("=" * 60)


if __name__ == "__main__":
    main()
