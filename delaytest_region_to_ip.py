#!/usr/bin/env python3
"""Local Zone / Region → 외부 IP 지연 비교.

Chicago Local Zone EC2와 Virginia Region EC2에서 각각 SSM probe를 실행해
동일 외부 IP까지의 RTT를 집계·비교합니다.

사전조건:
  python installer_region_to_ip.py --ip 50.149.100.145

실행:
  python delaytest_region_to_ip.py --method icmp
  python delaytest_region_to_ip.py --method tcp --count 30 --ports 22,80,443
  python delaytest_region_to_ip.py --ip 50.149.100.145 --method icmp --count 30
"""

from __future__ import annotations

import argparse
import json
import re
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import boto3
from botocore.exceptions import ClientError, NoCredentialsError

from delaytest_local_to_region import (
    ensure_ssm_online,
    run_ssm_probe,
    summarize,
)

ICMP_PORT_LABEL = 0  # 결과 JSON에서 ICMP를 구분하기 위한 가상 포트

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = SCRIPT_DIR / "config_region_to_ip.json"
L2R_CONFIG_PATH = SCRIPT_DIR / "config_local_to_region.json"
RESULTS_DIR = SCRIPT_DIR / "results"

DEFAULT_COUNT = 30
DEFAULT_INTERVAL = 1.0
DEFAULT_PORTS = [22, 80, 443]
DEFAULT_REMOTE_IP = "50.149.100.145"


def log(msg: str) -> None:
    print(msg, flush=True)


def _fmt_ms(v: Any) -> str:
    return f"{v:.3f}" if isinstance(v, (int, float)) else "n/a"


def load_config() -> dict[str, Any]:
    if CONFIG_PATH.is_file():
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("targets"):
            return data
    # installer_region_to_ip 없이 l2r config만 있는 경우 fallback
    if L2R_CONFIG_PATH.is_file():
        l2r = json.loads(L2R_CONFIG_PATH.read_text(encoding="utf-8"))
        if isinstance(l2r, dict) and l2r.get("targets"):
            log(f"경고: {CONFIG_PATH.name} 없음 — {L2R_CONFIG_PATH.name} 로 진행")
            return {
                "mode": "region-to-ip",
                "region": l2r.get("region") or "us-east-1",
                "ports": l2r.get("ports") or list(DEFAULT_PORTS),
                "remote_ip": DEFAULT_REMOTE_IP,
                "local_id": l2r.get("source_id") or "chicago",
                "region_id": l2r.get("dest_id") or "virginia",
                "targets": l2r.get("targets") or {},
            }
    raise FileNotFoundError(
        f"{CONFIG_PATH} 없음. 먼저 `python installer_region_to_ip.py`를 실행하세요."
    )


def python_tcp_ping(host: str, port: int, timeout: float = 5.0) -> float | None:
    start = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return (time.perf_counter() - start) * 1000.0
    except ConnectionRefusedError:
        return (time.perf_counter() - start) * 1000.0
    except OSError as exc:
        if getattr(exc, "errno", None) in (61, 111):
            return (time.perf_counter() - start) * 1000.0
        return None


def run_local_pc_probes(
    host: str, ports: list[int], count: int, interval: float
) -> list[dict[str, Any]]:
    """시험 PC(서울 등) → remote IP 직접 측정."""
    results: list[dict[str, Any]] = []
    for port in ports:
        samples: list[float | None] = []
        for i in range(count):
            rtt = python_tcp_ping(host, port)
            samples.append(rtt)
            tag = f"{rtt:.3f} ms" if rtt is not None else "fail"
            log(f"  [pc] {host}:{port} [{i + 1}/{count}] {tag}")
            if i + 1 < count:
                time.sleep(interval)
        results.append(
            {
                "host": host,
                "port": port,
                "tool": "python-tcp-local",
                "samples_ms": samples,
                "stats": summarize(samples),
            }
        )
    return results


def _port_label(port: Any) -> str:
    if port == ICMP_PORT_LABEL or port == "icmp":
        return "icmp"
    return str(port)


def print_path_summary(path_id: str, source: dict, host: str, results: list[dict]) -> None:
    log("\n" + "#" * 78)
    log(
        f"{path_id}  |  {source.get('id')} ({source.get('az')}) → {host}"
    )
    log("#" * 78)
    header = (
        f"{'Proto':>6}  {'Min':>8}  {'Avg':>8}  {'Max':>8}  "
        f"{'Stdev':>8}  {'P50':>8}  {'P95':>8}  {'Loss%':>6}  {'~1-way':>8}"
    )
    log(header)
    log("-" * len(header))
    for r in results:
        s = r["stats"]
        log(
            f"{_port_label(r['port']):>6}  {_fmt_ms(s['min_ms']):>8}  {_fmt_ms(s['avg_ms']):>8}  "
            f"{_fmt_ms(s['max_ms']):>8}  {_fmt_ms(s['stdev_ms']):>8}  "
            f"{_fmt_ms(s['p50_ms']):>8}  {_fmt_ms(s['p95_ms']):>8}  "
            f"{s['loss_pct']:>6.1f}  {_fmt_ms(s['approx_one_way_ms']):>8}"
        )
    log("#" * 78)


def pick_compare_port(paths: list[dict[str, Any]], preferred: list[Any]) -> Any | None:
    """loss < 100% 인 포트 중 preferred 우선."""
    for port in preferred:
        ok = True
        for path in paths:
            matched = next((r for r in path["results"] if r["port"] == port), None)
            if not matched or matched["stats"].get("avg_ms") is None:
                ok = False
                break
        if ok:
            return port
    for path in paths:
        for r in path["results"]:
            if r["stats"].get("avg_ms") is not None:
                return r["port"]
    return None


def build_icmp_probe_script(host: str, count: int, interval: float) -> str:
    """소스 EC2에서 ICMP ping RTT를 측정 (stdout에 JSON 한 줄)."""
    return f"""#!/bin/bash
set -euo pipefail
python3 - <<'PY'
import json, re, subprocess, time, statistics, math

HOST = {host!r}
COUNT = {int(count)}
INTERVAL = {float(interval)}

def icmp_rtt(host, timeout=3.0):
    # Linux: ping -c 1 -W <sec>
    try:
        proc = subprocess.run(
            ["ping", "-c", "1", "-W", str(max(1, int(timeout))), host],
            capture_output=True, text=True, timeout=timeout + 2,
        )
    except Exception:
        return None
    m = re.search(r"time[=:]\\s*([0-9]+(?:\\.[0-9]+)?)\\s*ms", proc.stdout or "", re.I)
    if m:
        return float(m.group(1))
    return None

def summarize(samples):
    ok = [s for s in samples if s is not None]
    lost = len(samples) - len(ok)
    if not ok:
        return {{
            "sent": len(samples), "received": 0, "loss_pct": 100.0,
            "min_ms": None, "avg_ms": None, "max_ms": None, "stdev_ms": None,
            "p50_ms": None, "p95_ms": None, "approx_one_way_ms": None,
        }}
    ok_sorted = sorted(ok)
    avg = statistics.mean(ok)
    stdev = statistics.stdev(ok) if len(ok) > 1 else 0.0
    p50 = statistics.median(ok)
    p95_idx = min(len(ok_sorted) - 1, max(0, math.ceil(0.95 * len(ok_sorted)) - 1))
    return {{
        "sent": len(samples),
        "received": len(ok),
        "loss_pct": round(100.0 * lost / len(samples), 2),
        "min_ms": round(min(ok), 3),
        "avg_ms": round(avg, 3),
        "max_ms": round(max(ok), 3),
        "stdev_ms": round(stdev, 3),
        "p50_ms": round(p50, 3),
        "p95_ms": round(ok_sorted[p95_idx], 3),
        "approx_one_way_ms": round(avg / 2.0, 3),
    }}

samples = []
for i in range(COUNT):
    rtt = icmp_rtt(HOST)
    samples.append(rtt)
    tag = f"{{rtt:.3f}} ms" if rtt is not None else "fail"
    print(f"[probe] {{HOST}}:icmp [{{i+1}}/{{COUNT}}] {{tag}}", flush=True)
    if i + 1 < COUNT:
        time.sleep(INTERVAL)

results = [{{
    "host": HOST,
    "port": 0,
    "proto": "icmp",
    "tool": "ping-ssm",
    "samples_ms": samples,
    "stats": summarize(samples),
}}]
print("RESULT_JSON:" + json.dumps({{"results": results}}, separators=(",", ":")))
PY
"""


def run_ssm_icmp_probe(
    ssm,
    *,
    instance_id: str,
    host: str,
    count: int,
    interval: float,
    timeout_sec: float,
) -> tuple[list[dict[str, Any]], str]:
    script = build_icmp_probe_script(host, count, interval)
    cmd_timeout = int(timeout_sec) + int(count * (interval + 2)) + 60

    log(f"SSM SendCommand → {instance_id}")
    log(f"  target host={host} proto=icmp count={count} interval={interval}s")
    resp = ssm.send_command(
        InstanceIds=[instance_id],
        DocumentName="AWS-RunShellScript",
        Parameters={"commands": [script]},
        TimeoutSeconds=max(60, min(cmd_timeout, 172800)),
        Comment="delay-test-r2i: Local/Region to IP ICMP RTT",
    )
    command_id = resp["Command"]["CommandId"]
    log(f"  CommandId={command_id}")

    deadline = time.time() + cmd_timeout
    invocation: dict[str, Any] | None = None
    while time.time() < deadline:
        time.sleep(4)
        try:
            inv = ssm.get_command_invocation(
                CommandId=command_id,
                InstanceId=instance_id,
            )
        except ClientError as exc:
            if "InvocationDoesNotExist" in str(exc):
                continue
            raise
        status = inv.get("Status")
        if status in ("Success", "Cancelled", "TimedOut", "Failed"):
            invocation = inv
            break
        log(f"  SSM status={status} …")

    if invocation is None:
        raise RuntimeError(f"SSM 명령 대기 시간 초과: {command_id}")

    stdout = invocation.get("StandardOutputContent") or ""
    stderr = invocation.get("StandardErrorContent") or ""
    status = invocation.get("Status")
    log(f"  SSM 완료: Status={status}")
    if stderr.strip():
        for line in stderr.strip().splitlines()[-20:]:
            log(f"  stderr: {line}")
    for line in stdout.splitlines():
        if line.startswith("[probe]"):
            log(f"  {line}")

    result_line = None
    for line in stdout.splitlines():
        if line.startswith("RESULT_JSON:"):
            result_line = line[len("RESULT_JSON:") :]
    if not result_line:
        raise RuntimeError(
            f"probe JSON을 찾지 못했습니다. Status={status}\n"
            f"stdout tail:\n{stdout[-1500:]}\nstderr:\n{stderr[-800:]}"
        )

    payload = json.loads(result_line)
    results = payload.get("results") or []
    for r in results:
        if "samples_ms" in r:
            r["stats"] = summarize(r["samples_ms"])
    return results, stdout


def print_comparison(paths: list[dict[str, Any]], remote_ip: str, method: str) -> None:
    preferred: list[Any] = [ICMP_PORT_LABEL, 22, 80, 443] if method == "icmp" else [22, 80, 443]
    port = pick_compare_port(paths, preferred)
    label = _port_label(port) if port is not None else None
    log("\n" + "=" * 78)
    log(f"비교 요약  |  remote={remote_ip}" + (f"  proto={label}" if label else ""))
    log("=" * 78)
    if port is None:
        log("비교 가능한 성공 샘플이 없습니다 (전원 loss).")
        log("=" * 78)
        return

    rows = []
    for path in paths:
        matched = next((r for r in path["results"] if r["port"] == port), None)
        s = (matched or {}).get("stats") or {}
        rows.append(
            {
                "id": path["id"],
                "from": path["source"].get("id"),
                "az": path["source"].get("az"),
                "avg": s.get("avg_ms"),
                "p50": s.get("p50_ms"),
                "p95": s.get("p95_ms"),
                "stdev": s.get("stdev_ms"),
                "loss": s.get("loss_pct"),
                "one_way": s.get("approx_one_way_ms"),
            }
        )

    header = (
        f"{'Path':<16}  {'From':<10}  {'AZ':<18}  "
        f"{'Avg':>8}  {'P50':>8}  {'P95':>8}  {'Stdev':>8}  {'Loss%':>6}  {'~1-way':>8}"
    )
    log(header)
    log("-" * len(header))
    for row in rows:
        log(
            f"{row['id']:<16}  {str(row['from'] or ''):<10}  {str(row['az'] or ''):<18}  "
            f"{_fmt_ms(row['avg']):>8}  {_fmt_ms(row['p50']):>8}  {_fmt_ms(row['p95']):>8}  "
            f"{_fmt_ms(row['stdev']):>8}  "
            f"{(row['loss'] if row['loss'] is not None else float('nan')):>6.1f}  "
            f"{_fmt_ms(row['one_way']):>8}"
        )

    by_id = {r["id"]: r for r in rows}
    local = by_id.get("local-to-ip")
    region = by_id.get("region-to-ip")
    if (
        local
        and region
        and isinstance(local.get("avg"), (int, float))
        and isinstance(region.get("avg"), (int, float))
    ):
        delta = local["avg"] - region["avg"]
        faster = "local(Chicago LZ)" if delta < 0 else "region(Virginia)"
        log("-" * len(header))
        log(
            f"local − region avg = {delta:+.3f} ms  "
            f"→ {faster} 쪽이 {abs(delta):.3f} ms 더 낮음 ({label})"
        )
    log("=" * 78)


def _probe_one(
    ssm,
    *,
    method: str,
    instance_id: str,
    host: str,
    ports: list[int],
    count: int,
    interval: float,
    timeout_sec: float,
) -> list[dict[str, Any]]:
    if method == "icmp":
        results, _ = run_ssm_icmp_probe(
            ssm,
            instance_id=instance_id,
            host=host,
            count=count,
            interval=interval,
            timeout_sec=timeout_sec,
        )
        return results
    results, _ = run_ssm_probe(
        ssm,
        instance_id=instance_id,
        host=host,
        ports=ports,
        count=count,
        interval=interval,
        timeout_sec=timeout_sec,
    )
    return results


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Chicago Local Zone / Virginia Region → 외부 IP 지연 비교 (SSM)"
    )
    parser.add_argument("--ip", default=None, help="원격 IP (기본: config 또는 50.149.100.145)")
    parser.add_argument("--ports", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--count", type=int, default=DEFAULT_COUNT)
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL)
    parser.add_argument(
        "--method",
        choices=("icmp", "tcp"),
        default="icmp",
        help="측정 방식 (기본 icmp — 대상 IP가 TCP 미응답인 경우)",
    )
    parser.add_argument(
        "--include-pc",
        action="store_true",
        help="시험 PC(로컬) → IP 측정도 포함",
    )
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument(
        "--paths",
        default="local,region",
        help="측정 경로: local,region,pc 콤마 구분 (기본 local,region)",
    )
    args = parser.parse_args()

    try:
        config = load_config()
    except FileNotFoundError as exc:
        log(str(exc))
        return 1

    remote_ip = (args.ip or config.get("remote_ip") or DEFAULT_REMOTE_IP).strip()
    targets = config.get("targets") or {}
    local_id = config.get("local_id") or "chicago"
    region_id = config.get("region_id") or "virginia"
    local = targets.get(local_id)
    region = targets.get(region_id)

    if args.port:
        ports = [args.port]
    elif args.ports:
        ports = [int(p.strip()) for p in args.ports.split(",") if p.strip()]
    else:
        ports = [p for p in (config.get("ports") or DEFAULT_PORTS) if p in (22, 80, 443)]
        ports = ports or list(DEFAULT_PORTS)

    wanted = {p.strip().lower() for p in args.paths.split(",") if p.strip()}
    if args.include_pc:
        wanted.add("pc")

    if "local" in wanted and not local:
        log(f"config에 local({local_id})이 없습니다. installer_region_to_ip.py를 실행하세요.")
        return 1
    if "region" in wanted and not region:
        log(f"config에 region({region_id})이 없습니다. installer_region_to_ip.py를 실행하세요.")
        return 1

    aws_region = config.get("region") or "us-east-1"
    try:
        session = boto3.Session(region_name=aws_region)
        ssm = session.client("ssm")
        session.client("sts").get_caller_identity()
    except NoCredentialsError:
        log("AWS 자격 증명이 없습니다.")
        return 1

    log("=== Local Zone / Region → IP delay test ===")
    log(f"remote: {remote_ip}")
    log(
        f"method={args.method} "
        f"{'ports=' + str(ports) + ' ' if args.method == 'tcp' else ''}"
        f"count={args.count} interval={args.interval}s paths={sorted(wanted)}"
    )

    path_results: list[dict[str, Any]] = []

    try:
        if "local" in wanted:
            assert local is not None
            ensure_ssm_online(ssm, local["instance_id"], timeout=args.timeout)
            log(f"\n--- local-to-ip: {local_id} ({local.get('az')}) → {remote_ip} ---")
            results = _probe_one(
                ssm,
                method=args.method,
                instance_id=local["instance_id"],
                host=remote_ip,
                ports=ports,
                count=args.count,
                interval=args.interval,
                timeout_sec=args.timeout,
            )
            entry = {
                "id": "local-to-ip",
                "source": {
                    "id": local_id,
                    "label": local.get("label"),
                    "kind": local.get("kind"),
                    "az": local.get("az"),
                    "instance_id": local["instance_id"],
                    "private_ip": local.get("private_ip"),
                    "public_ip": local.get("public_ip"),
                },
                "host": remote_ip,
                "results": results,
            }
            print_path_summary(entry["id"], entry["source"], remote_ip, results)
            path_results.append(entry)

        if "region" in wanted:
            assert region is not None
            ensure_ssm_online(ssm, region["instance_id"], timeout=args.timeout)
            log(f"\n--- region-to-ip: {region_id} ({region.get('az')}) → {remote_ip} ---")
            results = _probe_one(
                ssm,
                method=args.method,
                instance_id=region["instance_id"],
                host=remote_ip,
                ports=ports,
                count=args.count,
                interval=args.interval,
                timeout_sec=args.timeout,
            )
            entry = {
                "id": "region-to-ip",
                "source": {
                    "id": region_id,
                    "label": region.get("label"),
                    "kind": region.get("kind"),
                    "az": region.get("az"),
                    "instance_id": region["instance_id"],
                    "private_ip": region.get("private_ip"),
                    "public_ip": region.get("public_ip"),
                },
                "host": remote_ip,
                "results": results,
            }
            print_path_summary(entry["id"], entry["source"], remote_ip, results)
            path_results.append(entry)

        if "pc" in wanted:
            log(f"\n--- pc-to-ip: local-pc → {remote_ip} ---")
            if args.method == "icmp":
                samples: list[float | None] = []
                for i in range(args.count):
                    try:
                        proc = subprocess.run(
                            ["ping", "-c", "1", "-W", "2000", remote_ip],
                            capture_output=True,
                            text=True,
                            timeout=5,
                        )
                        m = re.search(
                            r"time[=:]\s*([0-9]+(?:\.[0-9]+)?)\s*ms",
                            proc.stdout or "",
                            re.I,
                        )
                        rtt = float(m.group(1)) if m else None
                    except Exception:
                        rtt = None
                    samples.append(rtt)
                    tag = f"{rtt:.3f} ms" if rtt is not None else "fail"
                    log(f"  [pc] {remote_ip}:icmp [{i + 1}/{args.count}] {tag}")
                    if i + 1 < args.count:
                        time.sleep(args.interval)
                results = [
                    {
                        "host": remote_ip,
                        "port": ICMP_PORT_LABEL,
                        "proto": "icmp",
                        "tool": "ping-local",
                        "samples_ms": samples,
                        "stats": summarize(samples),
                    }
                ]
            else:
                results = run_local_pc_probes(
                    remote_ip, ports, args.count, args.interval
                )
            entry = {
                "id": "pc-to-ip",
                "source": {
                    "id": "pc",
                    "label": "Local PC",
                    "kind": "local-pc",
                    "az": None,
                    "instance_id": None,
                    "private_ip": None,
                    "public_ip": None,
                },
                "host": remote_ip,
                "results": results,
            }
            print_path_summary(entry["id"], entry["source"], remote_ip, results)
            path_results.append(entry)

    except (ClientError, RuntimeError, json.JSONDecodeError) as exc:
        log(f"측정 실패: {exc}")
        return 1

    print_comparison(path_results, remote_ip, args.method)

    tool = "ping-ssm" if args.method == "icmp" else "python-tcp-ssm"
    payload = {
        "mode": "region-to-ip",
        "measured_at": datetime.now(timezone.utc).isoformat(),
        "remote_ip": remote_ip,
        "method": args.method,
        "count": args.count,
        "interval": args.interval,
        "tool": tool,
        "paths": path_results,
    }

    preferred: list[Any] = (
        [ICMP_PORT_LABEL] if args.method == "icmp" else list(ports)
    )
    port = pick_compare_port(path_results, preferred)
    comparison: dict[str, Any] = {"proto": _port_label(port), "port": port}
    if port is not None:
        avgs = {}
        for path in path_results:
            matched = next((r for r in path["results"] if r["port"] == port), None)
            if matched and matched["stats"].get("avg_ms") is not None:
                avgs[path["id"]] = matched["stats"]["avg_ms"]
        comparison["avg_ms"] = avgs
        if "local-to-ip" in avgs and "region-to-ip" in avgs:
            comparison["local_minus_region_ms"] = round(
                avgs["local-to-ip"] - avgs["region-to-ip"], 3
            )
    payload["comparison"] = comparison

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_path = RESULTS_DIR / f"r2i-{stamp}.json"
    latest = RESULTS_DIR / "latest-region-to-ip.json"
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    out_path.write_text(text, encoding="utf-8")
    latest.write_text(text, encoding="utf-8")
    log(f"\n결과 저장: {out_path}")
    log(f"최신 결과: {latest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
