#!/usr/bin/env python3
"""Region/Local → IP 지연 측정을 매시간 스케줄링하는 AWS 스택 설치.

기존 EC2(Chicago LZ + Virginia Region, SSM)를 재사용합니다.
EventBridge → Lambda → SSM probe → DynamoDB 저장, S3+CloudFront 대시보드.

사전조건:
  python installer_region_to_ip.py --ip <REMOTE_IP>
  # 또는 config_region_to_ip.json / config_local_to_region.json 존재

실행:
  python installer_region_to_ip_schedule.py
  python installer_region_to_ip_schedule.py --run-now
  python installer_region_to_ip_schedule.py --deploy-site-only
  python installer_region_to_ip_schedule.py --destroy --yes
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import boto3
from botocore.exceptions import ClientError, NoCredentialsError

SCRIPT_DIR = Path(__file__).resolve().parent
SCHEDULE_DIR = SCRIPT_DIR / "schedule"
CONFIG_PATH = SCRIPT_DIR / "config_region_to_ip_schedule.json"
R2I_CONFIG_PATH = SCRIPT_DIR / "config_region_to_ip.json"
L2R_CONFIG_PATH = SCRIPT_DIR / "config_local_to_region.json"

DEFAULT_REGION = "us-east-1"
DEFAULT_REMOTE_IP = "50.149.100.145"
NAME_PREFIX = "delay-test-r2i-sched"
SUITE = "region-to-ip"

STATIC_FILES = [
    ("index.html", "text/html; charset=utf-8", "public, max-age=300"),
    ("styles.css", "text/css; charset=utf-8", "public, max-age=300"),
    ("app.js", "application/javascript; charset=utf-8", "public, max-age=300"),
]


def log(msg: str) -> None:
    print(msg, flush=True)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError as exc:
        log(f"경고: {path.name} 파싱 실패 — {exc}")
        return {}


def save_config(config: dict[str, Any]) -> None:
    config["updated_at"] = utc_now()
    CONFIG_PATH.write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    log(f"config 저장: {CONFIG_PATH}")


def load_probe_targets(args: argparse.Namespace) -> dict[str, Any]:
    """EC2 instance IDs / remote IP를 config 또는 CLI에서 수집."""
    r2i = load_json(R2I_CONFIG_PATH)
    l2r = load_json(L2R_CONFIG_PATH)
    sched = load_json(CONFIG_PATH)

    targets = (r2i.get("targets") or l2r.get("targets") or {})
    local_id = r2i.get("local_id") or l2r.get("source_id") or "chicago"
    region_id = r2i.get("region_id") or l2r.get("dest_id") or "virginia"
    local = targets.get(local_id) or {}
    region = targets.get(region_id) or {}

    chicago_id = (
        args.chicago_instance_id
        or sched.get("chicago_instance_id")
        or local.get("instance_id")
    )
    virginia_id = (
        args.virginia_instance_id
        or sched.get("virginia_instance_id")
        or region.get("instance_id")
    )
    remote_ip = (
        args.ip
        or sched.get("remote_ip")
        or r2i.get("remote_ip")
        or DEFAULT_REMOTE_IP
    )
    aws_region = (
        args.region
        or sched.get("region")
        or r2i.get("region")
        or l2r.get("region")
        or DEFAULT_REGION
    )

    if not chicago_id or not virginia_id:
        raise RuntimeError(
            "Chicago/Virginia instance_id를 찾지 못했습니다.\n"
            "  1) python installer_region_to_ip.py 를 먼저 실행하거나\n"
            "  2) --chicago-instance-id / --virginia-instance-id 를 지정하세요."
        )

    return {
        "region": aws_region,
        "remote_ip": str(remote_ip).strip(),
        "chicago_instance_id": chicago_id,
        "virginia_instance_id": virginia_id,
        "chicago_az": local.get("az") or "us-east-1-chi-2a",
        "virginia_az": region.get("az") or "us-east-1a",
        "method": args.method,
        "count": args.count,
        "interval": args.interval,
    }


def wait_until(predicate, *, timeout: float, interval: float = 3.0, label: str = "") -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(interval)
    raise TimeoutError(f"대기 초과: {label or 'condition'}")


# ---------------------------------------------------------------------------
# DynamoDB
# ---------------------------------------------------------------------------


def ensure_table(ddb, table_name: str) -> dict[str, Any]:
    try:
        resp = ddb.describe_table(TableName=table_name)
        log(f"DynamoDB 기존 테이블 사용: {table_name}")
        return resp["Table"]
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise

    log(f"DynamoDB 테이블 생성: {table_name}")
    ddb.create_table(
        TableName=table_name,
        AttributeDefinitions=[
            {"AttributeName": "suite", "AttributeType": "S"},
            {"AttributeName": "measured_at", "AttributeType": "S"},
        ],
        KeySchema=[
            {"AttributeName": "suite", "KeyType": "HASH"},
            {"AttributeName": "measured_at", "KeyType": "RANGE"},
        ],
        BillingMode="PAY_PER_REQUEST",
        Tags=[
            {"Key": "Project", "Value": "delay-test"},
            {"Key": "Component", "Value": "region-to-ip-schedule"},
        ],
    )
    wait_until(
        lambda: ddb.describe_table(TableName=table_name)["Table"]["TableStatus"]
        == "ACTIVE",
        timeout=180,
        label=f"DynamoDB {table_name}",
    )
    # TTL
    try:
        ddb.update_time_to_live(
            TableName=table_name,
            TimeToLiveSpecification={"Enabled": True, "AttributeName": "ttl"},
        )
    except ClientError as exc:
        log(f"TTL 설정 경고(무시 가능): {exc}")
    return ddb.describe_table(TableName=table_name)["Table"]


def delete_table(ddb, table_name: str) -> None:
    try:
        ddb.delete_table(TableName=table_name)
        log(f"DynamoDB 삭제 요청: {table_name}")
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ResourceNotFoundException":
            log(f"DynamoDB 없음: {table_name}")
            return
        raise

    deadline = time.time() + 180
    while time.time() < deadline:
        try:
            ddb.describe_table(TableName=table_name)
            time.sleep(3)
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ResourceNotFoundException":
                log(f"DynamoDB 삭제 완료: {table_name}")
                return
            raise
    log(f"경고: DynamoDB 삭제 대기 시간 초과: {table_name}")


# ---------------------------------------------------------------------------
# S3 + CloudFront
# ---------------------------------------------------------------------------


def ensure_bucket(s3, bucket: str, region: str) -> None:
    try:
        s3.head_bucket(Bucket=bucket)
        log(f"S3 기존 버킷 사용: {bucket}")
        return
    except ClientError:
        pass

    log(f"S3 버킷 생성: {bucket}")
    params: dict[str, Any] = {"Bucket": bucket}
    if region != "us-east-1":
        params["CreateBucketConfiguration"] = {"LocationConstraint": region}
    s3.create_bucket(**params)
    s3.put_public_access_block(
        Bucket=bucket,
        PublicAccessBlockConfiguration={
            "BlockPublicAcls": True,
            "IgnorePublicAcls": True,
            "BlockPublicPolicy": True,
            "RestrictPublicBuckets": True,
        },
    )


def empty_and_delete_bucket(s3, bucket: str) -> None:
    try:
        s3.head_bucket(Bucket=bucket)
    except ClientError:
        log(f"S3 없음: {bucket}")
        return

    log(f"S3 객체 비우기: {bucket}")
    paginator = s3.get_paginator("list_object_versions")
    for page in paginator.paginate(Bucket=bucket):
        to_delete = []
        for obj in page.get("Versions") or []:
            to_delete.append({"Key": obj["Key"], "VersionId": obj["VersionId"]})
        for obj in page.get("DeleteMarkers") or []:
            to_delete.append({"Key": obj["Key"], "VersionId": obj["VersionId"]})
        if to_delete:
            s3.delete_objects(Bucket=bucket, Delete={"Objects": to_delete})

    # non-versioned fallback
    paginator2 = s3.get_paginator("list_objects_v2")
    for page in paginator2.paginate(Bucket=bucket):
        keys = [{"Key": o["Key"]} for o in page.get("Contents") or []]
        if keys:
            s3.delete_objects(Bucket=bucket, Delete={"Objects": keys})

    s3.delete_bucket(Bucket=bucket)
    log(f"S3 삭제: {bucket}")


def upload_site(s3, bucket: str, history_seed: dict[str, Any] | None = None) -> None:
    if not SCHEDULE_DIR.is_dir():
        raise RuntimeError(f"schedule 디렉터리 없음: {SCHEDULE_DIR}")

    for name, content_type, cache in STATIC_FILES:
        path = SCHEDULE_DIR / name
        if not path.is_file():
            raise FileNotFoundError(path)
        log(f"S3 업로드: s3://{bucket}/{name}")
        s3.put_object(
            Bucket=bucket,
            Key=name,
            Body=path.read_bytes(),
            ContentType=content_type,
            CacheControl=cache,
        )

    history_path = SCHEDULE_DIR / "data" / "history.json"
    if history_seed is not None:
        body = json.dumps(history_seed, ensure_ascii=False, indent=2).encode("utf-8")
    elif history_path.is_file():
        # keep existing remote history if present
        try:
            existing = s3.get_object(Bucket=bucket, Key="data/history.json")
            body = existing["Body"].read()
            log("S3 history.json 유지(기존 데이터 보존)")
        except ClientError:
            body = history_path.read_bytes()
            log("S3 업로드: data/history.json (시드)")
    else:
        body = json.dumps(
            {
                "suite": SUITE,
                "updated_at": None,
                "remote_ip": None,
                "method": "icmp",
                "runs": [],
                "latest": None,
            },
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8")

    # only overwrite history if missing
    try:
        s3.head_object(Bucket=bucket, Key="data/history.json")
        log("S3 data/history.json 이미 존재 — 덮어쓰지 않음")
    except ClientError:
        s3.put_object(
            Bucket=bucket,
            Key="data/history.json",
            Body=body,
            ContentType="application/json; charset=utf-8",
            CacheControl="no-cache, max-age=0",
        )
        log("S3 업로드: data/history.json")


def ensure_cloudfront_oac(cf, name: str) -> str:
    existing = cf.list_origin_access_controls(MaxItems="50").get(
        "OriginAccessControlList", {}
    ).get("Items") or []
    for item in existing:
        if item.get("Name") == name:
            log(f"CloudFront OAC 기존 사용: {item['Id']}")
            return item["Id"]

    log(f"CloudFront OAC 생성: {name}")
    resp = cf.create_origin_access_control(
        OriginAccessControlConfig={
            "Name": name,
            "Description": "delay-test region-to-ip dashboard",
            "SigningProtocol": "sigv4",
            "SigningBehavior": "always",
            "OriginAccessControlOriginType": "s3",
        }
    )
    return resp["OriginAccessControl"]["Id"]


def put_bucket_policy_for_oac(s3, bucket: str, distribution_arn: str) -> None:
    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "AllowCloudFrontServicePrincipalRead",
                "Effect": "Allow",
                "Principal": {"Service": "cloudfront.amazonaws.com"},
                "Action": "s3:GetObject",
                "Resource": f"arn:aws:s3:::{bucket}/*",
                "Condition": {
                    "StringEquals": {"AWS:SourceArn": distribution_arn}
                },
            }
        ],
    }
    s3.put_bucket_policy(Bucket=bucket, Policy=json.dumps(policy))
    log("S3 버킷 정책(CloudFront OAC) 적용")


def ensure_cloudfront(
    cf,
    s3,
    *,
    bucket: str,
    region: str,
    oac_id: str,
    existing_id: str | None,
) -> dict[str, Any]:
    origin_domain = f"{bucket}.s3.{region}.amazonaws.com"
    if region == "us-east-1":
        origin_domain = f"{bucket}.s3.amazonaws.com"

    if existing_id:
        try:
            dist = cf.get_distribution(Id=existing_id)["Distribution"]
            log(f"CloudFront 기존 배포 사용: {existing_id}")
            put_bucket_policy_for_oac(s3, bucket, dist["ARN"])
            return dist
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "NoSuchDistribution":
                raise
            log(f"기존 CloudFront ID 무효 — 새로 생성: {existing_id}")

    caller = f"delay-test-{int(time.time())}"
    log("CloudFront 배포 생성…")
    resp = cf.create_distribution(
        DistributionConfig={
            "CallerReference": caller,
            "Comment": "delay-test region-to-ip latency dashboard",
            "Enabled": True,
            "DefaultRootObject": "index.html",
            "Origins": {
                "Quantity": 1,
                "Items": [
                    {
                        "Id": "s3-origin",
                        "DomainName": origin_domain,
                        "S3OriginConfig": {"OriginAccessIdentity": ""},
                        "OriginAccessControlId": oac_id,
                    }
                ],
            },
            "DefaultCacheBehavior": {
                "TargetOriginId": "s3-origin",
                "ViewerProtocolPolicy": "redirect-to-https",
                "AllowedMethods": {
                    "Quantity": 2,
                    "Items": ["GET", "HEAD"],
                    "CachedMethods": {"Quantity": 2, "Items": ["GET", "HEAD"]},
                },
                "Compress": True,
                "CachePolicyId": "658327ea-f89d-4fab-a63d-7e88639e58f6",  # CachingOptimized
                "OriginRequestPolicyId": "88a5eaf4-2fd4-4709-b370-b4c650ea3fcf",  # CORS-S3Origin
            },
            "CacheBehaviors": {
                "Quantity": 1,
                "Items": [
                    {
                        "PathPattern": "data/*",
                        "TargetOriginId": "s3-origin",
                        "ViewerProtocolPolicy": "redirect-to-https",
                        "AllowedMethods": {
                            "Quantity": 2,
                            "Items": ["GET", "HEAD"],
                            "CachedMethods": {
                                "Quantity": 2,
                                "Items": ["GET", "HEAD"],
                            },
                        },
                        "Compress": True,
                        # CachingDisabled — history.json 즉시 반영
                        "CachePolicyId": "4135ea2d-6df8-44a3-9df3-4b5a84be39ad",
                        "OriginRequestPolicyId": "88a5eaf4-2fd4-4709-b370-b4c650ea3fcf",
                    }
                ],
            },
            "PriceClass": "PriceClass_100",
        }
    )
    dist = resp["Distribution"]
    put_bucket_policy_for_oac(s3, bucket, dist["ARN"])
    log(f"CloudFront 생성: {dist['Id']}  domain={dist['DomainName']}")
    log("  (배포 전파에 수 분 걸릴 수 있습니다)")
    return dist


def disable_and_delete_cloudfront(cf, distribution_id: str | None) -> None:
    if not distribution_id:
        return
    try:
        got = cf.get_distribution_config(Id=distribution_id)
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "NoSuchDistribution":
            log(f"CloudFront 없음: {distribution_id}")
            return
        raise

    cfg = got["DistributionConfig"]
    etag = got["ETag"]
    if cfg.get("Enabled"):
        cfg["Enabled"] = False
        log(f"CloudFront 비활성화: {distribution_id}")
        cf.update_distribution(
            Id=distribution_id, IfMatch=etag, DistributionConfig=cfg
        )
        wait_until(
            lambda: cf.get_distribution(Id=distribution_id)["Distribution"]["Status"]
            == "Deployed"
            and not cf.get_distribution(Id=distribution_id)["Distribution"][
                "DistributionConfig"
            ]["Enabled"],
            timeout=900,
            interval=15,
            label=f"CloudFront disable {distribution_id}",
        )
        etag = cf.get_distribution_config(Id=distribution_id)["ETag"]

    log(f"CloudFront 삭제: {distribution_id}")
    cf.delete_distribution(Id=distribution_id, IfMatch=etag)


def delete_oac(cf, oac_id: str | None) -> None:
    if not oac_id:
        return
    try:
        got = cf.get_origin_access_control(Id=oac_id)
        etag = got["ETag"]
        cf.delete_origin_access_control(Id=oac_id, IfMatch=etag)
        log(f"CloudFront OAC 삭제: {oac_id}")
    except ClientError as exc:
        code = exc.response["Error"]["Code"]
        if code in ("NoSuchOriginAccessControl", "EntityNotFound"):
            log(f"OAC 없음: {oac_id}")
            return
        # may still be associated briefly
        log(f"OAC 삭제 경고: {exc}")


# ---------------------------------------------------------------------------
# IAM + Lambda + EventBridge
# ---------------------------------------------------------------------------


def ensure_lambda_role(
    iam, role_name: str, region: str, account: str, *, table_name: str, bucket: str
) -> str:
    assume = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "lambda.amazonaws.com"},
                "Action": "sts:AssumeRole",
            }
        ],
    }
    try:
        role = iam.get_role(RoleName=role_name)["Role"]
        log(f"IAM Role 기존 사용: {role_name}")
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "NoSuchEntity":
            raise
        log(f"IAM Role 생성: {role_name}")
        role = iam.create_role(
            RoleName=role_name,
            AssumeRolePolicyDocument=json.dumps(assume),
            Description="delay-test region-to-ip scheduled probe",
            Tags=[
                {"Key": "Project", "Value": "delay-test"},
                {"Key": "Component", "Value": "region-to-ip-schedule"},
            ],
        )["Role"]
        time.sleep(8)  # eventual consistency

    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "Logs",
                "Effect": "Allow",
                "Action": [
                    "logs:CreateLogGroup",
                    "logs:CreateLogStream",
                    "logs:PutLogEvents",
                ],
                "Resource": f"arn:aws:logs:{region}:{account}:*",
            },
            {
                "Sid": "SSM",
                "Effect": "Allow",
                "Action": [
                    "ssm:SendCommand",
                    "ssm:GetCommandInvocation",
                    "ssm:ListCommandInvocations",
                    "ssm:DescribeInstanceInformation",
                ],
                "Resource": "*",
            },
            {
                "Sid": "DDB",
                "Effect": "Allow",
                "Action": [
                    "dynamodb:PutItem",
                    "dynamodb:GetItem",
                    "dynamodb:Query",
                    "dynamodb:UpdateItem",
                ],
                "Resource": f"arn:aws:dynamodb:{region}:{account}:table/{table_name}",
            },
            {
                "Sid": "S3",
                "Effect": "Allow",
                "Action": ["s3:GetObject", "s3:PutObject", "s3:ListBucket"],
                "Resource": [
                    f"arn:aws:s3:::{bucket}",
                    f"arn:aws:s3:::{bucket}/*",
                ],
            },
        ],
    }
    iam.put_role_policy(
        RoleName=role_name,
        PolicyName=f"{NAME_PREFIX}-inline",
        PolicyDocument=json.dumps(policy),
    )
    return role["Arn"]


def build_lambda_zip() -> bytes:
    src = SCHEDULE_DIR / "lambda_function.py"
    if not src.is_file():
        raise FileNotFoundError(src)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("lambda_function.py", src.read_text(encoding="utf-8"))
    return buf.getvalue()


def ensure_lambda(
    lam,
    *,
    function_name: str,
    role_arn: str,
    env: dict[str, str],
) -> dict[str, Any]:
    zipped = build_lambda_zip()
    runtime = "python3.12"
    handler = "lambda_function.handler"
    timeout = 600
    memory = 256

    try:
        lam.get_function(FunctionName=function_name)
        log(f"Lambda 업데이트: {function_name}")
        lam.update_function_code(
            FunctionName=function_name,
            ZipFile=zipped,
        )
        waiter_deadline = time.time() + 120
        while time.time() < waiter_deadline:
            cfg = lam.get_function_configuration(FunctionName=function_name)
            if cfg.get("LastUpdateStatus") in (None, "Successful"):
                if cfg.get("State") == "Active":
                    break
            if cfg.get("LastUpdateStatus") == "Failed":
                raise RuntimeError(cfg.get("LastUpdateStatusReason") or "Lambda update failed")
            time.sleep(2)
        lam.update_function_configuration(
            FunctionName=function_name,
            Role=role_arn,
            Handler=handler,
            Runtime=runtime,
            Timeout=timeout,
            MemorySize=memory,
            Environment={"Variables": env},
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
        log(f"Lambda 생성: {function_name}")
        lam.create_function(
            FunctionName=function_name,
            Runtime=runtime,
            Role=role_arn,
            Handler=handler,
            Code={"ZipFile": zipped},
            Timeout=timeout,
            MemorySize=memory,
            Environment={"Variables": env},
            Description="Hourly Chicago LZ / Virginia → remote IP latency via SSM",
            Tags={
                "Project": "delay-test",
                "Component": "region-to-ip-schedule",
            },
        )
        wait_until(
            lambda: lam.get_function(FunctionName=function_name)["Configuration"][
                "State"
            ]
            == "Active",
            timeout=120,
            label=f"Lambda {function_name}",
        )

    return lam.get_function(FunctionName=function_name)["Configuration"]


def delete_lambda(lam, function_name: str) -> None:
    try:
        lam.delete_function(FunctionName=function_name)
        log(f"Lambda 삭제: {function_name}")
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ResourceNotFoundException":
            log(f"Lambda 없음: {function_name}")
            return
        raise


def delete_role(iam, role_name: str) -> None:
    try:
        for p in iam.list_role_policies(RoleName=role_name).get("PolicyNames") or []:
            iam.delete_role_policy(RoleName=role_name, PolicyName=p)
        for p in iam.list_attached_role_policies(RoleName=role_name).get(
            "AttachedPolicies"
        ) or []:
            iam.detach_role_policy(RoleName=role_name, PolicyArn=p["PolicyArn"])
        iam.delete_role(RoleName=role_name)
        log(f"IAM Role 삭제: {role_name}")
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "NoSuchEntity":
            log(f"IAM Role 없음: {role_name}")
            return
        raise


def ensure_schedule(
    events,
    lam,
    *,
    rule_name: str,
    function_name: str,
    function_arn: str,
    account: str,
    region: str,
) -> str:
    log(f"EventBridge 규칙: {rule_name} (rate 1 hour)")
    events.put_rule(
        Name=rule_name,
        ScheduleExpression="rate(1 hour)",
        State="ENABLED",
        Description="Trigger delay-test region-to-ip hourly probe",
    )
    rule_arn = events.describe_rule(Name=rule_name)["Arn"]
    # permission
    stmt_id = f"{NAME_PREFIX}-events"
    try:
        lam.remove_permission(FunctionName=function_name, StatementId=stmt_id)
    except ClientError:
        pass
    lam.add_permission(
        FunctionName=function_name,
        StatementId=stmt_id,
        Action="lambda:InvokeFunction",
        Principal="events.amazonaws.com",
        SourceArn=rule_arn,
    )
    events.put_targets(
        Rule=rule_name,
        Targets=[
            {
                "Id": "lambda",
                "Arn": function_arn,
                "Input": json.dumps({"source": "eventbridge.schedule", "suite": SUITE}),
            }
        ],
    )
    return rule_arn


def delete_schedule(events, lam, rule_name: str, function_name: str) -> None:
    try:
        targets = events.list_targets_by_rule(Rule=rule_name).get("Targets") or []
        if targets:
            events.remove_targets(Rule=rule_name, Ids=[t["Id"] for t in targets])
        events.delete_rule(Name=rule_name)
        log(f"EventBridge 규칙 삭제: {rule_name}")
    except ClientError as exc:
        if exc.response["Error"]["Code"] not in ("ResourceNotFoundException",):
            # older API may use different code
            if "not found" not in str(exc).lower():
                log(f"EventBridge 삭제 경고: {exc}")
    try:
        lam.remove_permission(
            FunctionName=function_name, StatementId=f"{NAME_PREFIX}-events"
        )
    except ClientError:
        pass


# ---------------------------------------------------------------------------
# Install / Destroy / Run
# ---------------------------------------------------------------------------


def install(args: argparse.Namespace) -> int:
    targets = load_probe_targets(args)
    region = targets["region"]

    session = boto3.Session(region_name=region)
    sts = session.client("sts")
    identity = sts.get_caller_identity()
    account = identity["Account"]

    table_name = f"{NAME_PREFIX}-results"
    bucket = f"{NAME_PREFIX}-dash-{account}"
    role_name = f"{NAME_PREFIX}-lambda-role"
    function_name = f"{NAME_PREFIX}-probe"
    rule_name = f"{NAME_PREFIX}-hourly"
    oac_name = f"{NAME_PREFIX}-oac"

    ddb = session.client("dynamodb")
    s3 = session.client("s3")
    iam = session.client("iam")
    lam = session.client("lambda")
    events = session.client("events")
    # CloudFront is global but API is in us-east-1 conventionally
    cf = boto3.client("cloudfront")

    existing = load_json(CONFIG_PATH)

    log("=== region-to-ip 스케줄 스택 설치 ===")
    log(f"account={account} region={region}")
    log(f"remote_ip={targets['remote_ip']}")
    log(f"chicago={targets['chicago_instance_id']}  virginia={targets['virginia_instance_id']}")
    log(f"method={targets['method']} count={targets['count']} interval={targets['interval']}")

    table = ensure_table(ddb, table_name)
    ensure_bucket(s3, bucket, region)
    upload_site(s3, bucket)

    oac_id = existing.get("cloudfront_oac_id")
    if oac_id:
        try:
            cf.get_origin_access_control(Id=oac_id)
        except ClientError:
            oac_id = None
    if not oac_id:
        oac_id = ensure_cloudfront_oac(cf, oac_name)

    dist = ensure_cloudfront(
        cf,
        s3,
        bucket=bucket,
        region=region,
        oac_id=oac_id,
        existing_id=existing.get("cloudfront_distribution_id"),
    )

    role_arn = ensure_lambda_role(
        iam, role_name, region, account, table_name=table_name, bucket=bucket
    )
    env = {
        "TABLE_NAME": table_name,
        "BUCKET_NAME": bucket,
        "HISTORY_KEY": "data/history.json",
        "REMOTE_IP": targets["remote_ip"],
        "CHICAGO_INSTANCE_ID": targets["chicago_instance_id"],
        "VIRGINIA_INSTANCE_ID": targets["virginia_instance_id"],
        "CHICAGO_AZ": targets["chicago_az"],
        "VIRGINIA_AZ": targets["virginia_az"],
        "METHOD": targets["method"],
        "COUNT": str(targets["count"]),
        "INTERVAL": str(targets["interval"]),
        "PORTS": args.ports,
        "PROBE_TIMEOUT": str(args.probe_timeout),
        "MAX_HISTORY": str(args.max_history),
    }

    fn = ensure_lambda(
        lam,
        function_name=function_name,
        role_arn=role_arn,
        env=env,
    )
    function_arn = fn["FunctionArn"]
    rule_arn = ensure_schedule(
        events,
        lam,
        rule_name=rule_name,
        function_name=function_name,
        function_arn=function_arn,
        account=account,
        region=region,
    )

    dashboard_url = f"https://{dist['DomainName']}/"
    config = {
        "mode": "region-to-ip-schedule",
        "suite": SUITE,
        "region": region,
        "account": account,
        "remote_ip": targets["remote_ip"],
        "method": targets["method"],
        "count": targets["count"],
        "interval": targets["interval"],
        "chicago_instance_id": targets["chicago_instance_id"],
        "virginia_instance_id": targets["virginia_instance_id"],
        "chicago_az": targets["chicago_az"],
        "virginia_az": targets["virginia_az"],
        "table_name": table_name,
        "table_arn": table.get("TableArn"),
        "bucket": bucket,
        "lambda_function": function_name,
        "lambda_arn": function_arn,
        "lambda_role": role_name,
        "eventbridge_rule": rule_name,
        "eventbridge_rule_arn": rule_arn,
        "cloudfront_distribution_id": dist["Id"],
        "cloudfront_domain": dist["DomainName"],
        "cloudfront_oac_id": oac_id,
        "dashboard_url": dashboard_url,
        "schedule": "rate(1 hour)",
        "created_at": existing.get("created_at") or utc_now(),
    }
    save_config(config)

    log("\n=== 설치 요약 ===")
    log(f"  DynamoDB : {table_name}")
    log(f"  S3       : {bucket}")
    log(f"  Lambda   : {function_name}")
    log(f"  Schedule : {rule_name} → rate(1 hour)")
    log(f"  Dashboard: {dashboard_url}")
    log("\n즉시 1회 실행: python installer_region_to_ip_schedule.py --run-now")
    log("사이트만 재업로드: python installer_region_to_ip_schedule.py --deploy-site-only")
    log("삭제: python installer_region_to_ip_schedule.py --destroy --yes")

    if args.run_now:
        return run_now(args)
    return 0


def destroy(args: argparse.Namespace) -> int:
    if not args.yes:
        log("--yes 없이 삭제할 수 없습니다.")
        return 1

    config = load_json(CONFIG_PATH)
    region = args.region or config.get("region") or DEFAULT_REGION
    session = boto3.Session(region_name=region)
    account = session.client("sts").get_caller_identity()["Account"]

    table_name = config.get("table_name") or f"{NAME_PREFIX}-results"
    bucket = config.get("bucket") or f"{NAME_PREFIX}-dash-{account}"
    function_name = config.get("lambda_function") or f"{NAME_PREFIX}-probe"
    role_name = config.get("lambda_role") or f"{NAME_PREFIX}-lambda-role"
    rule_name = config.get("eventbridge_rule") or f"{NAME_PREFIX}-hourly"
    dist_id = config.get("cloudfront_distribution_id")
    oac_id = config.get("cloudfront_oac_id")

    log("=== region-to-ip 스케줄 스택 삭제 ===")
    events = session.client("events")
    lam = session.client("lambda")
    delete_schedule(events, lam, rule_name, function_name)
    delete_lambda(lam, function_name)
    delete_role(session.client("iam"), role_name)

    cf = boto3.client("cloudfront")
    try:
        disable_and_delete_cloudfront(cf, dist_id)
    except Exception as exc:  # noqa: BLE001
        log(f"CloudFront 삭제 경고: {exc}")
    delete_oac(cf, oac_id)

    empty_and_delete_bucket(session.client("s3"), bucket)
    delete_table(session.client("dynamodb"), table_name)

    if CONFIG_PATH.is_file():
        CONFIG_PATH.unlink()
        log(f"삭제: {CONFIG_PATH}")

    log("삭제 완료 (EC2/SG 등 probe 인프라는 유지됩니다)")
    return 0


def run_now(args: argparse.Namespace) -> int:
    config = load_json(CONFIG_PATH)
    if not config.get("lambda_function"):
        log("스케줄 스택이 없습니다. 먼저 installer_region_to_ip_schedule.py 를 실행하세요.")
        return 1
    region = config.get("region") or DEFAULT_REGION
    lam = boto3.Session(region_name=region).client("lambda")
    payload = {"source": "manual.run-now", "suite": SUITE}
    if args.ip:
        payload["remote_ip"] = args.ip
    log(f"Lambda 동기 호출: {config['lambda_function']} (수 분 소요 가능)")
    resp = lam.invoke(
        FunctionName=config["lambda_function"],
        InvocationType="RequestResponse",
        Payload=json.dumps(payload).encode("utf-8"),
    )
    raw = resp["Payload"].read().decode("utf-8")
    log(f"StatusCode={resp.get('StatusCode')} FunctionError={resp.get('FunctionError')}")
    try:
        body = json.loads(raw)
        log(json.dumps(body, ensure_ascii=False, indent=2))
    except json.JSONDecodeError:
        log(raw)
    if config.get("dashboard_url"):
        log(f"\n대시보드: {config['dashboard_url']}")
    return 0 if not resp.get("FunctionError") else 1


def deploy_site_only(args: argparse.Namespace) -> int:
    config = load_json(CONFIG_PATH)
    if not config.get("bucket"):
        log("config에 bucket이 없습니다. 전체 설치를 먼저 실행하세요.")
        return 1
    region = config.get("region") or DEFAULT_REGION
    s3 = boto3.Session(region_name=region).client("s3")
    # force re-upload static, keep history
    upload_site(s3, config["bucket"])
    # force static overwrite even if history exists — re-upload static files already done
    for name, content_type, cache in STATIC_FILES:
        path = SCHEDULE_DIR / name
        s3.put_object(
            Bucket=config["bucket"],
            Key=name,
            Body=path.read_bytes(),
            ContentType=content_type,
            CacheControl=cache,
        )
    log(f"대시보드 정적 파일 재배포 완료 → {config.get('dashboard_url')}")
    return 0


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="EventBridge+Lambda+SSM+DynamoDB+CloudFront region-to-ip 스케줄 설치"
    )
    p.add_argument("--region", default=None, help=f"AWS region (기본 {DEFAULT_REGION})")
    p.add_argument("--ip", default=None, help=f"원격 IP (기본 config/{DEFAULT_REMOTE_IP})")
    p.add_argument("--chicago-instance-id", default=None)
    p.add_argument("--virginia-instance-id", default=None)
    p.add_argument("--method", choices=("icmp", "tcp"), default="icmp")
    p.add_argument("--count", type=int, default=30)
    p.add_argument("--interval", type=float, default=1.0)
    p.add_argument("--ports", default="22,80,443")
    p.add_argument("--probe-timeout", type=float, default=180.0)
    p.add_argument("--max-history", type=int, default=720)
    p.add_argument("--run-now", action="store_true", help="설치 후(또는 단독) 즉시 1회 실행")
    p.add_argument(
        "--deploy-site-only",
        action="store_true",
        help="HTML/CSS/JS만 S3에 재업로드",
    )
    p.add_argument("--destroy", action="store_true")
    p.add_argument("--yes", "-y", action="store_true")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    try:
        if args.destroy:
            return destroy(args)

        cfg = load_json(CONFIG_PATH)

        # 이미 설치된 스택에 대해 사이트만 / 즉시 실행만
        if args.deploy_site_only and cfg.get("bucket"):
            rc = deploy_site_only(args)
            if args.run_now:
                return run_now(args) if rc == 0 else rc
            return rc

        if args.run_now and cfg.get("lambda_function") and not _wants_reinstall(args):
            return run_now(args)

        return install(args)
    except NoCredentialsError:
        log("AWS 자격 증명이 없습니다.")
        return 1
    except (ClientError, RuntimeError, TimeoutError, FileNotFoundError) as exc:
        log(f"실패: {exc}")
        return 1


def _wants_reinstall(args: argparse.Namespace) -> bool:
    """CLI로 인스턴스/측정 설정을 명시하면 스택을 갱신한다."""
    return bool(
        args.chicago_instance_id
        or args.virginia_instance_id
        or args.ip
        or args.method != "icmp"
        or args.count != 30
        or args.interval != 1.0
    )


if __name__ == "__main__":
    sys.exit(main())
