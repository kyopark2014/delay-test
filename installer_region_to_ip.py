#!/usr/bin/env python3
"""Local Zone / Region → 외부 IP 지연 비교용 환경 설치.

installer_local_to_region.py 로 Chicago Local Zone + Virginia Region EC2
(SSM IAM, SG peer)를 구성한 뒤, 외부 IP로의 경로 비교용 config를 저장합니다.

비교 구간:
  - local (Chicago LZ)  ↔ remote IP
  - region (Virginia)   ↔ remote IP

실행:
  python installer_region_to_ip.py
  python installer_region_to_ip.py --ip 50.149.100.145
  python installer_region_to_ip.py --force-new
  python installer_region_to_ip.py --destroy --yes
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from botocore.exceptions import ClientError

import installer_local_to_region as l2r

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = SCRIPT_DIR / "config_region_to_ip.json"
L2R_CONFIG_PATH = SCRIPT_DIR / "config_local_to_region.json"

DEFAULT_REMOTE_IP = "50.149.100.145"
DEFAULT_PORTS = [22, 80, 443]


def log(msg: str) -> None:
    print(msg, flush=True)


def load_config() -> dict[str, Any]:
    if CONFIG_PATH.is_file():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError as exc:
            log(f"config 파싱 실패, 새로 작성: {exc}")
    return {"mode": "region-to-ip", "targets": {}}


def save_config(config: dict[str, Any]) -> None:
    CONFIG_PATH.write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    log(f"config 저장: {CONFIG_PATH}")


def build_r2i_config(l2r_config: dict[str, Any], remote_ip: str, ports: list[int]) -> dict[str, Any]:
    targets = l2r_config.get("targets") or {}
    local_id = l2r_config.get("source_id") or l2r.SOURCE_ID
    region_id = l2r_config.get("dest_id") or l2r.DEST_ID
    return {
        "mode": "region-to-ip",
        "region": l2r_config.get("region") or l2r.DEFAULT_REGION,
        "my_ip": l2r_config.get("my_ip"),
        "vpc_id": l2r_config.get("vpc_id"),
        "security_group_id": l2r_config.get("security_group_id"),
        "iam_instance_profile": l2r_config.get("iam_instance_profile"),
        "ports": ports or l2r_config.get("ports") or list(DEFAULT_PORTS),
        "remote_ip": remote_ip,
        "local_id": local_id,
        "region_id": region_id,
        "paths": [
            {
                "id": "local-to-ip",
                "from": local_id,
                "to": remote_ip,
                "note": "Chicago Local Zone → remote IP (Internet)",
            },
            {
                "id": "region-to-ip",
                "from": region_id,
                "to": remote_ip,
                "note": "Virginia Region → remote IP (Internet)",
            },
        ],
        "targets": targets,
        "l2r_config": str(L2R_CONFIG_PATH.name),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def install(args: argparse.Namespace) -> int:
    remote_ip = (args.ip or DEFAULT_REMOTE_IP).strip()
    ports = [int(p.strip()) for p in args.ports.split(",") if p.strip()]

    if args.destroy:
        # 인프라는 l2r과 공유 — l2r uninstaller로 정리하고 r2i config만 삭제
        log("=== Region/Local → IP 환경 삭제 (l2r 인프라 공유) ===")
        rc = l2r.install(args)
        if CONFIG_PATH.is_file():
            CONFIG_PATH.unlink()
            log(f"삭제: {CONFIG_PATH}")
        return rc

    log("=== Local Zone / Region → 외부 IP 지연 비교 환경 설치 ===")
    log(f"remote IP: {remote_ip}")
    log("기반 인프라: installer_local_to_region.py (Chicago LZ + Virginia Region)")

    # l2r installer에 동일 인자를 넘겨 EC2/SSM/SG 구성
    rc = l2r.install(args)
    if rc != 0:
        return rc

    if not L2R_CONFIG_PATH.is_file():
        log(f"실패: {L2R_CONFIG_PATH} 가 없습니다.")
        return 1

    l2r_config = json.loads(L2R_CONFIG_PATH.read_text(encoding="utf-8"))
    config = build_r2i_config(l2r_config, remote_ip, ports)
    save_config(config)

    local = (config.get("targets") or {}).get(config["local_id"], {})
    region = (config.get("targets") or {}).get(config["region_id"], {})

    log("\n=== 설치 요약 (region-to-ip) ===")
    log(
        f"  [local/{config['local_id']}]  {local.get('az')}  "
        f"private={local.get('private_ip')}  public={local.get('public_ip')}"
    )
    log(
        f"  [region/{config['region_id']}] {region.get('az')}  "
        f"private={region.get('private_ip')}  public={region.get('public_ip')}"
    )
    log(f"  [remote] {remote_ip}")
    log("\n측정: python delaytest_region_to_ip.py")
    log("삭제: python installer_region_to_ip.py --destroy --yes")
    return 0


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=(
            "Local Zone / Region → 외부 IP 지연 비교 환경 설치 "
            "(installer_local_to_region.py 재사용)"
        )
    )
    p.add_argument(
        "--ip",
        default=DEFAULT_REMOTE_IP,
        help=f"비교 대상 외부 IP (기본 {DEFAULT_REMOTE_IP})",
    )
    p.add_argument("--region", default=l2r.DEFAULT_REGION)
    p.add_argument("--ports", default=",".join(str(x) for x in DEFAULT_PORTS))
    p.add_argument("--vpc-id", default=None)
    p.add_argument("--ami", default=None)
    p.add_argument("--force-new", action="store_true")
    p.add_argument("--instance-type-lz", default=None)
    p.add_argument("--instance-type-region", default=None)
    p.add_argument("--ssm-wait", type=float, default=300.0)
    p.add_argument("--destroy", action="store_true")
    p.add_argument("--yes", "-y", action="store_true")
    p.add_argument("--keep-iam", action="store_true")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    try:
        return install(args)
    except ClientError as exc:
        log(f"AWS API 오류: {exc}")
        return 1
    except Exception as exc:
        log(f"실패: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
