#!/usr/bin/env python3
"""Hourly region-to-ip latency probe via SSM → DynamoDB + S3 history.

Triggered by EventBridge. Sends ICMP (or TCP) probes from Chicago LZ and
Virginia Region EC2 instances to a remote IP, then stores the run.
"""

from __future__ import annotations

import concurrent.futures
import json
import math
import os
import statistics
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import boto3
from botocore.exceptions import ClientError

ICMP_PORT_LABEL = 0


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None or value == "":
        raise RuntimeError(f"missing env: {name}")
    return value


def summarize(samples: list[float | None]) -> dict[str, Any]:
    ok = [s for s in samples if s is not None]
    lost = len(samples) - len(ok)
    if not ok:
        return {
            "sent": len(samples),
            "received": 0,
            "loss_pct": 100.0,
            "min_ms": None,
            "avg_ms": None,
            "max_ms": None,
            "stdev_ms": None,
            "p50_ms": None,
            "p95_ms": None,
            "approx_one_way_ms": None,
        }
    ok_sorted = sorted(ok)
    avg = statistics.mean(ok)
    stdev = statistics.stdev(ok) if len(ok) > 1 else 0.0
    p50 = statistics.median(ok)
    p95_idx = min(len(ok_sorted) - 1, max(0, math.ceil(0.95 * len(ok_sorted)) - 1))
    return {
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
    }


def build_icmp_probe_script(host: str, count: int, interval: float) -> str:
    return f"""#!/bin/bash
set -euo pipefail
python3 - <<'PY'
import json, re, subprocess, time, statistics, math

HOST = {host!r}
COUNT = {int(count)}
INTERVAL = {float(interval)}

def icmp_rtt(host, timeout=3.0):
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


def build_tcp_probe_script(host: str, ports: list[int], count: int, interval: float) -> str:
    ports_lit = ",".join(str(p) for p in ports)
    return f"""#!/bin/bash
set -euo pipefail
python3 - <<'PY'
import json, socket, time, statistics, math

HOST = {host!r}
PORTS = [{ports_lit}]
COUNT = {int(count)}
INTERVAL = {float(interval)}

def tcp_rtt(host, port, timeout=5.0):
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

results = []
for port in PORTS:
    samples = []
    for i in range(COUNT):
        rtt = tcp_rtt(HOST, port)
        samples.append(rtt)
        tag = f"{{rtt:.3f}} ms" if rtt is not None else "fail"
        print(f"[probe] {{HOST}}:{{port}} [{{i+1}}/{{COUNT}}] {{tag}}", flush=True)
        if i + 1 < COUNT:
            time.sleep(INTERVAL)
    results.append({{
        "host": HOST,
        "port": port,
        "proto": "tcp",
        "tool": "python-tcp-ssm",
        "samples_ms": samples,
        "stats": summarize(samples),
    }})
print("RESULT_JSON:" + json.dumps({{"results": results}}, separators=(",", ":")))
PY
"""


def ensure_ssm_online(ssm, instance_id: str, timeout: float = 90.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        resp = ssm.describe_instance_information(
            Filters=[{"Key": "InstanceIds", "Values": [instance_id]}]
        )
        infos = resp.get("InstanceInformationList") or []
        if infos and infos[0].get("PingStatus") == "Online":
            return
        time.sleep(4)
    raise RuntimeError(f"SSM Online이 아닙니다: {instance_id}")


def wait_ssm_result(
    ssm,
    *,
    command_id: str,
    instance_id: str,
    timeout_sec: float,
) -> list[dict[str, Any]]:
    deadline = time.time() + timeout_sec
    invocation: dict[str, Any] | None = None
    while time.time() < deadline:
        time.sleep(3)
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

    if invocation is None:
        raise RuntimeError(f"SSM 대기 초과: {command_id}")

    stdout = invocation.get("StandardOutputContent") or ""
    stderr = invocation.get("StandardErrorContent") or ""
    status = invocation.get("Status")
    result_line = None
    for line in stdout.splitlines():
        if line.startswith("RESULT_JSON:"):
            result_line = line[len("RESULT_JSON:") :]
    if not result_line:
        raise RuntimeError(
            f"probe JSON 없음 Status={status}\n"
            f"stdout tail:\n{stdout[-1200:]}\nstderr:\n{stderr[-600:]}"
        )
    payload = json.loads(result_line)
    results = payload.get("results") or []
    for r in results:
        if "samples_ms" in r:
            r["stats"] = summarize(r["samples_ms"])
    return results


def run_ssm_probe(
    ssm,
    *,
    instance_id: str,
    host: str,
    method: str,
    ports: list[int],
    count: int,
    interval: float,
    timeout_sec: float,
) -> list[dict[str, Any]]:
    ensure_ssm_online(ssm, instance_id, timeout=min(90.0, timeout_sec))
    if method == "tcp":
        script = build_tcp_probe_script(host, ports, count, interval)
        comment = "delay-test-r2i-schedule: TCP RTT"
    else:
        script = build_icmp_probe_script(host, count, interval)
        comment = "delay-test-r2i-schedule: ICMP RTT"

    cmd_timeout = int(timeout_sec) + int(count * (interval + 2)) + 60
    resp = ssm.send_command(
        InstanceIds=[instance_id],
        DocumentName="AWS-RunShellScript",
        Parameters={"commands": [script]},
        TimeoutSeconds=max(60, min(cmd_timeout, 172800)),
        Comment=comment,
    )
    command_id = resp["Command"]["CommandId"]
    return wait_ssm_result(
        ssm,
        command_id=command_id,
        instance_id=instance_id,
        timeout_sec=float(cmd_timeout),
    )


def to_dynamo(obj: Any) -> Any:
    if isinstance(obj, float):
        return Decimal(str(obj))
    if isinstance(obj, dict):
        return {k: to_dynamo(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [to_dynamo(v) for v in obj]
    return obj


def pick_primary_stats(results: list[dict[str, Any]], method: str) -> dict[str, Any]:
    preferred = [ICMP_PORT_LABEL] if method == "icmp" else [22, 80, 443]
    for port in preferred:
        matched = next((r for r in results if r.get("port") == port), None)
        if matched and (matched.get("stats") or {}).get("avg_ms") is not None:
            return matched["stats"]
    for r in results:
        if (r.get("stats") or {}).get("avg_ms") is not None:
            return r["stats"]
    return {}


def load_history(s3, bucket: str, key: str) -> dict[str, Any]:
    try:
        obj = s3.get_object(Bucket=bucket, Key=key)
        data = json.loads(obj["Body"].read().decode("utf-8"))
        if isinstance(data, dict) and isinstance(data.get("runs"), list):
            return data
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") not in (
            "NoSuchKey",
            "404",
            "NotFound",
        ):
            raise
    return {
        "suite": "region-to-ip",
        "updated_at": None,
        "runs": [],
    }


def save_history(s3, bucket: str, key: str, history: dict[str, Any]) -> None:
    body = json.dumps(history, ensure_ascii=False, separators=(",", ":"))
    s3.put_object(
        Bucket=bucket,
        Key=key,
        Body=body.encode("utf-8"),
        ContentType="application/json; charset=utf-8",
        CacheControl="no-cache, max-age=0",
    )


def handler(event: dict[str, Any] | None, context: Any) -> dict[str, Any]:
    event = event or {}
    table_name = _env("TABLE_NAME")
    bucket = _env("BUCKET_NAME")
    history_key = os.environ.get("HISTORY_KEY", "data/history.json")
    remote_ip = _env("REMOTE_IP")
    chicago_id = _env("CHICAGO_INSTANCE_ID")
    virginia_id = _env("VIRGINIA_INSTANCE_ID")
    method = os.environ.get("METHOD", "icmp").lower()
    count = int(os.environ.get("COUNT", "30"))
    interval = float(os.environ.get("INTERVAL", "1.0"))
    ports = [
        int(p.strip())
        for p in os.environ.get("PORTS", "22,80,443").split(",")
        if p.strip()
    ]
    timeout_sec = float(os.environ.get("PROBE_TIMEOUT", "180"))
    max_history = int(os.environ.get("MAX_HISTORY", "720"))  # ~30 days hourly

    # allow one-off overrides from EventBridge / manual invoke
    if isinstance(event.get("remote_ip"), str) and event["remote_ip"].strip():
        remote_ip = event["remote_ip"].strip()
    if isinstance(event.get("method"), str) and event["method"].strip():
        method = event["method"].strip().lower()
    if event.get("count") is not None:
        count = int(event["count"])

    ssm = boto3.client("ssm")
    ddb = boto3.resource("dynamodb").Table(table_name)
    s3 = boto3.client("s3")

    measured_at = datetime.now(timezone.utc)
    run_id = measured_at.strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]

    sources = {
        "local-to-ip": {
            "id": "chicago",
            "label": "Local Zone (Chicago)",
            "kind": "local-zone",
            "az": os.environ.get("CHICAGO_AZ", "us-east-1-chi-2a"),
            "instance_id": chicago_id,
        },
        "region-to-ip": {
            "id": "virginia",
            "label": "Region (Virginia, us-east-1)",
            "kind": "region",
            "az": os.environ.get("VIRGINIA_AZ", "us-east-1a"),
            "instance_id": virginia_id,
        },
    }

    path_results: list[dict[str, Any]] = []
    errors: dict[str, str] = {}

    def _probe(path_id: str) -> tuple[str, list[dict[str, Any]] | None, str | None]:
        src = sources[path_id]
        try:
            results = run_ssm_probe(
                ssm,
                instance_id=src["instance_id"],
                host=remote_ip,
                method=method,
                ports=ports,
                count=count,
                interval=interval,
                timeout_sec=timeout_sec,
            )
            return path_id, results, None
        except Exception as exc:  # noqa: BLE001 — capture per-path failure
            return path_id, None, str(exc)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futs = [
            pool.submit(_probe, "local-to-ip"),
            pool.submit(_probe, "region-to-ip"),
        ]
        for fut in concurrent.futures.as_completed(futs):
            path_id, results, err = fut.result()
            src = sources[path_id]
            if err:
                errors[path_id] = err
                path_results.append(
                    {
                        "id": path_id,
                        "source": src,
                        "host": remote_ip,
                        "results": [],
                        "error": err,
                    }
                )
            else:
                path_results.append(
                    {
                        "id": path_id,
                        "source": src,
                        "host": remote_ip,
                        "results": results or [],
                    }
                )

    # stable order
    order = {"local-to-ip": 0, "region-to-ip": 1}
    path_results.sort(key=lambda p: order.get(p["id"], 99))

    summary: dict[str, Any] = {
        "local_avg_ms": None,
        "region_avg_ms": None,
        "local_p50_ms": None,
        "region_p50_ms": None,
        "local_p95_ms": None,
        "region_p95_ms": None,
        "local_loss_pct": None,
        "region_loss_pct": None,
        "delta_ms": None,
    }
    by_id = {p["id"]: p for p in path_results}
    local_stats = pick_primary_stats(by_id.get("local-to-ip", {}).get("results") or [], method)
    region_stats = pick_primary_stats(by_id.get("region-to-ip", {}).get("results") or [], method)
    if local_stats.get("avg_ms") is not None:
        summary["local_avg_ms"] = local_stats["avg_ms"]
        summary["local_p50_ms"] = local_stats.get("p50_ms")
        summary["local_p95_ms"] = local_stats.get("p95_ms")
        summary["local_loss_pct"] = local_stats.get("loss_pct")
    if region_stats.get("avg_ms") is not None:
        summary["region_avg_ms"] = region_stats["avg_ms"]
        summary["region_p50_ms"] = region_stats.get("p50_ms")
        summary["region_p95_ms"] = region_stats.get("p95_ms")
        summary["region_loss_pct"] = region_stats.get("loss_pct")
    if (
        isinstance(summary["local_avg_ms"], (int, float))
        and isinstance(summary["region_avg_ms"], (int, float))
    ):
        summary["delta_ms"] = round(
            float(summary["local_avg_ms"]) - float(summary["region_avg_ms"]), 3
        )

    status = "ok" if not errors else ("partial" if len(errors) < 2 else "failed")
    payload = {
        "suite": "region-to-ip",
        "run_id": run_id,
        "measured_at": measured_at.isoformat(),
        "remote_ip": remote_ip,
        "method": method,
        "count": count,
        "interval": interval,
        "tool": "ping-ssm" if method == "icmp" else "python-tcp-ssm",
        "status": status,
        "errors": errors or None,
        "summary": summary,
        "paths": path_results,
        "trigger": event.get("source") or event.get("detail-type") or "manual",
    }

    # DynamoDB item — drop heavy samples from attribute to stay small; keep full in S3 optional
    ddb_item = {
        "suite": "region-to-ip",
        "measured_at": payload["measured_at"],
        "run_id": run_id,
        "remote_ip": remote_ip,
        "method": method,
        "status": status,
        "local_avg_ms": summary["local_avg_ms"],
        "region_avg_ms": summary["region_avg_ms"],
        "local_p50_ms": summary["local_p50_ms"],
        "region_p50_ms": summary["region_p50_ms"],
        "local_p95_ms": summary["local_p95_ms"],
        "region_p95_ms": summary["region_p95_ms"],
        "local_loss_pct": summary["local_loss_pct"],
        "region_loss_pct": summary["region_loss_pct"],
        "delta_ms": summary["delta_ms"],
        "chicago_instance_id": chicago_id,
        "virginia_instance_id": virginia_id,
        "payload": payload,
        "ttl": int(measured_at.timestamp()) + 90 * 24 * 3600,  # ~90 days
    }
    ddb.put_item(Item=to_dynamo(ddb_item))

    # compact history for the static dashboard
    history = load_history(s3, bucket, history_key)
    history_run = {
        "run_id": run_id,
        "measured_at": payload["measured_at"],
        "remote_ip": remote_ip,
        "method": method,
        "status": status,
        "local_avg_ms": summary["local_avg_ms"],
        "region_avg_ms": summary["region_avg_ms"],
        "local_p50_ms": summary["local_p50_ms"],
        "region_p50_ms": summary["region_p50_ms"],
        "local_p95_ms": summary["local_p95_ms"],
        "region_p95_ms": summary["region_p95_ms"],
        "delta_ms": summary["delta_ms"],
        "local_loss_pct": summary["local_loss_pct"],
        "region_loss_pct": summary["region_loss_pct"],
    }
    runs = [r for r in history.get("runs") or [] if isinstance(r, dict)]
    runs.append(history_run)
    runs = runs[-max_history:]
    history = {
        "suite": "region-to-ip",
        "updated_at": payload["measured_at"],
        "remote_ip": remote_ip,
        "method": method,
        "runs": runs,
        "latest": history_run,
    }
    save_history(s3, bucket, history_key, history)

    # also stash full payload for drill-down
    s3.put_object(
        Bucket=bucket,
        Key=f"data/runs/{run_id}.json",
        Body=json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
        ContentType="application/json; charset=utf-8",
        CacheControl="public, max-age=3600",
    )

    return {
        "ok": status != "failed",
        "status": status,
        "run_id": run_id,
        "summary": summary,
        "errors": errors or None,
        "history_count": len(runs),
    }
