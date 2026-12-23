"""Local preflight and post-deployment verification. Never performs deployment."""
import copy
from datetime import datetime, timezone
from hashlib import file_digest
import json
import math
import os
import shutil
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request

from .evidence import evaluate_assertions, health, Incomplete, resolve_field, validate_assertions
from .runner import checked, evidence_files, fingerprint, read, run, save
from .source import prepare, relative

_MISMATCH_STATUSES = frozenset({"ENVIRONMENT_MISMATCH", "VERSION_MISMATCH", "ARTIFACT_MISMATCH"})


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def observe(url, timeout):
    parts = urlsplit(url)
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.fragment):
        raise Incomplete("需要无凭证的 HTTP(S) 观测地址")
    request = Request(url, headers={"Accept": "application/json", "Cache-Control": "no-cache"})
    with build_opener(NoRedirect).open(request, timeout=timeout) as response:
        if response.status != 200:
            raise Incomplete(f"观测请求返回 HTTP {response.status}")
        raw = response.read(1048577)
    if len(raw) > 1048576:
        raise Incomplete("观测数据超过 1 MiB")
    return json.loads(raw)


def build(task, repo, result, config, out):
    argv = config.get("build")
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv):
        raise Incomplete("release.build 需要构建命令参数列表")
    if not isinstance(config.get("artifact"), str):
        raise Incomplete("缺少 release.artifact")
    artifact = relative(config["artifact"])
    with TemporaryDirectory(prefix="build-") as tmp:
        source = Path(tmp) / "work"
        meta = {}
        if prepare(task, repo, result["commit"], source, meta) or meta["files"] != result["files"]:
            raise Incomplete("构建源码与受测提交不一致")
        target = source / artifact
        if target.exists():
            raise Incomplete("产物必须由本轮构建生成")
        env = dict(os.environ, PYTHONUTF8="1", PYTHONPATH="", PYTHONDONTWRITEBYTECODE="1")
        env.update(task.get("env", {}))
        env.pop("DEEPSEEK_API_KEY", None)
        env.pop("HARNESS_WEBHOOK_URL", None)
        cmd = [arg.replace("{python}", sys.executable).replace("{commit}", result["commit"]) for arg in argv]
        with (out / "build.log").open("wb") as log:
            process = subprocess.run(cmd, cwd=source, env=env, timeout=task.get("timeout", 180),
                                     stdout=log, stderr=subprocess.STDOUT)
        if process.returncode:
            raise Incomplete(f"构建命令退出码 {process.returncode}")
        if not target.is_file() or not target.resolve().is_relative_to(source) or not target.stat().st_size:
            raise Incomplete("没有有效构建产物")
        stored = out / "artifact" / artifact.name
        stored.parent.mkdir()
        shutil.copyfile(target, stored)
        with stored.open("rb") as file:
            digest = file_digest(file, "sha256").hexdigest()
        return dict(path=stored.relative_to(out).as_posix(), sha256=digest, size=stored.stat().st_size)


def preflight(path, ref):
    task = checked(read(path))
    result, out = run(path, ref, phase="preflight")
    record = dict(status=result["status"], detail=result["detail"], commit=result.get("commit"),
                  source=fingerprint(result.get("files")), tests=result["id"], test_record=fingerprint(result))
    if result["status"] == "PASS":
        try:
            if not ref or not result.get("commit") or result["task_id"] != fingerprint(task):
                raise Incomplete("无法确认测试提交或任务配置")
            if not result.get("tests_ran"):
                raise Incomplete("无法确认实际运行的测试数量")
            config = task.get("release")
            if not isinstance(config, dict):
                raise Incomplete("未配置 release 构建和产物")
            record["artifact"] = build(task, Path(result["project"]), result, config, out)
            record.update(status="BUILT", detail="提交测试和构建通过，尚未核验运行环境")
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            record.update(status="INCOMPLETE", detail=str(exc))
    save(out / "build.json", record)
    lines = ["# 发布前检查", "", f"**{record['status']}** {record['detail']}", "",
             f"目标提交 {record['commit']}", "", "[测试报告](report.md) · [构建记录](build.json)"]
    if "artifact" in record:
        lines.extend(["", "产物 SHA-256 " + record["artifact"]["sha256"]])
    if (out / "build.log").exists():
        lines.extend(["", "[构建日志](build.log)"])
    (out / "preflight.md").write_text("\n".join(lines) + "\n", encoding="utf8")
    return record, out


def _snapshot_observation(data, assertions):
    if assertions is None:
        fields = ("environment", "version", "artifact_sha256", "calls", "applied", "reason",
                  "cache_hit", "documents", "candidates")
        return {k: data[k] for k in fields if k in data}
    kept = {k: data[k] for k in ("environment", "version", "artifact_sha256") if k in data}
    for section in ("require", "degraded_when"):
        for rule in assertions[section]:
            found, value = resolve_field(data, rule["field"])
            if not found:
                continue
            parts = rule["field"].split(".")
            cursor = kept
            for part in parts[:-1]:
                if not isinstance(cursor.get(part), dict):
                    cursor[part] = {}
                cursor = cursor[part]
            cursor[parts[-1]] = copy.deepcopy(value)
    return kept


def _max_consecutive_failures(sample_records):
    best = current = 0
    for item in sample_records:
        if item["status"] != "PASS":
            current += 1
            best = max(best, current)
        else:
            current = 0
    return best


def _confirmed_failure(sample_records):
    confirmed = []
    streak = []
    for item in sample_records:
        if item["status"] != "PASS":
            streak.append(item)
        else:
            if len(streak) >= 2:
                confirmed.extend(streak)
            streak = []
    if len(streak) >= 2:
        confirmed.extend(streak)
    if not confirmed:
        return None
    return next((item for item in confirmed if item["status"] == "DEGRADED"), confirmed[-1])


def _evaluate_sample(index, url, timeout, environment, commit, artifact_sha256,
                     document, validated_assertions, folder, multi_sample):
    sample_rec = dict(index=index, status="INCOMPLETE", detail="", elapsed_ms=0.0,
                      version_match=False, artifact_match=False, business="UNVERIFIED")
    started = time.monotonic()
    try:
        data = observe(url, timeout)
        if not isinstance(data, dict) or not data.get("environment"):
            raise Incomplete("缺少运行环境")
        snapshot = _snapshot_observation(data, validated_assertions)
        save(folder / "observation.json", snapshot)
        if multi_sample:
            save(folder / f"sample-{index}.json", snapshot)
        if data["environment"] != environment:
            status, detail = "ENVIRONMENT_MISMATCH", "返回的环境不是目标环境"
        elif not data.get("version"):
            raise Incomplete("缺少实例提交号")
        elif data["version"] != commit:
            status, detail = "VERSION_MISMATCH", f"运行提交 {data['version']} 与目标不一致"
        else:
            sample_rec["version_match"] = True
            if not data.get("artifact_sha256"):
                raise Incomplete("实例未返回产物指纹")
            if data["artifact_sha256"] != artifact_sha256:
                status, detail = "ARTIFACT_MISMATCH", "实例产物与本次构建不一致"
            else:
                sample_rec["artifact_match"] = True
                if validated_assertions is not None:
                    status, detail = evaluate_assertions(data, validated_assertions, commit)
                else:
                    status, detail = health(data, commit, document)
                sample_rec["business"] = status
    except (OSError, ValueError) as exc:
        status, detail = "INCOMPLETE", str(exc)
    sample_rec["elapsed_ms"] = round((time.monotonic() - started) * 1000, 2)
    sample_rec["status"] = status
    sample_rec["detail"] = detail
    return sample_rec


def verify_instance(out, url, environment, document=None, timeout=15, *,
                    assertions=None, samples=1, interval=0.0, sleep_fn=None):
    """Check a running instance against the tested build and business rules."""
    if type(samples) is not int or samples < 1:
        raise ValueError("samples 必须是大于等于 1 的整数")
    if isinstance(interval, bool) or not isinstance(interval, (int, float)) or not math.isfinite(interval) or interval < 0:
        raise ValueError("interval 必须是非负数字")
    if sleep_fn is not None and not callable(sleep_fn):
        raise ValueError("sleep_fn 必须可调用")
    sleeper = sleep_fn or time.sleep
    build_record = read(out / "build.json")
    result = read(out / "result.json")
    if (build_record.get("status") != "BUILT" or result.get("phase") != "preflight"
            or build_record.get("test_record") != fingerprint(result)
            or result["evidence"] != evidence_files(out) or result["status"] != "PASS"
            or result["commit"] != build_record.get("commit") or not result.get("commit")):
        raise Incomplete("缺少通过的构建或本次测试证据不一致")
    artifact = out / relative(build_record["artifact"]["path"])
    if not artifact.resolve().is_relative_to(out.resolve()):
        raise Incomplete("产物路径不在构建目录")
    with artifact.open("rb") as file:
        if file_digest(file, "sha256").hexdigest() != build_record["artifact"]["sha256"]:
            raise Incomplete("构建产物已改变")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    folder = out / "checks" / stamp
    folder.mkdir(parents=True)
    sample_records = []
    canary = dict(total=0, passed=0, failed=0, max_consecutive_failures=0, avg_latency_ms=0.0)
    record = dict(id=stamp, environment=environment, document=document,
                  commit=result["commit"], artifact=build_record["artifact"]["sha256"],
                  version_match=False, artifact_match=False, business="UNVERIFIED")
    try:
        if not isinstance(environment, str) or not environment.strip():
            raise Incomplete("缺少目标环境")
        has_doc = isinstance(document, str) and bool(document.strip())
        if not has_doc and assertions is None:
            raise Incomplete("需要指定 --document 或 --assertions 业务断言")
        validated_assertions = validate_assertions(assertions) if assertions is not None else None
        multi_sample = samples > 1
        for index in range(1, samples + 1):
            if index > 1 and interval > 0:
                sleeper(interval)
            sample_rec = _evaluate_sample(
                index, url, timeout, environment, result["commit"], record["artifact"],
                document, validated_assertions, folder, multi_sample,
            )
            sample_records.append(sample_rec)
            if sample_rec["status"] in _MISMATCH_STATUSES:
                break
        total = len(sample_records)
        passed = sum(1 for item in sample_records if item["status"] == "PASS")
        failed = total - passed
        max_consec = _max_consecutive_failures(sample_records)
        avg_latency = round(sum(item["elapsed_ms"] for item in sample_records) / total, 2) if total else 0.0
        canary = dict(total=total, passed=passed, failed=failed,
                      max_consecutive_failures=max_consec, avg_latency_ms=avg_latency)
        if samples == 1:
            one = sample_records[0]
            status, detail = one["status"], one["detail"]
            record["version_match"] = one["version_match"]
            record["artifact_match"] = one["artifact_match"]
            record["business"] = one["business"]
        else:
            mismatch = next((item for item in sample_records if item["status"] in _MISMATCH_STATUSES), None)
            if mismatch is not None:
                status = mismatch["status"]
                detail = f"第 {mismatch['index']} 次采样检测到不一致：{mismatch['detail']}"
                record["version_match"] = all(item["version_match"] for item in sample_records)
                record["artifact_match"] = all(item["artifact_match"] for item in sample_records)
                record["business"] = "UNVERIFIED"
            elif failed == 0:
                status = "PASS"
                detail = f"连续 {total} 次采样全部通过：{sample_records[-1]['detail']}"
                record["version_match"] = True
                record["artifact_match"] = True
                record["business"] = "PASS"
            elif max_consec >= 2:
                chosen = _confirmed_failure(sample_records)
                status = chosen["status"]
                detail = f"连续 {max_consec} 次采样异常（共 {failed}/{total} 次失败）：{chosen['detail']}"
                record["version_match"] = all(item["version_match"] for item in sample_records)
                record["artifact_match"] = all(item["artifact_match"] for item in sample_records)
                record["business"] = "DEGRADED" if status == "DEGRADED" else "UNVERIFIED"
            elif sample_records[-1]["status"] == "PASS":
                first_fail = next(item for item in sample_records if item["status"] != "PASS")
                status = "INCOMPLETE"
                detail = (f"存在单次瞬态异常，未达到连续恢复确认，建议复核"
                          f"（第 {first_fail['index']} 次 {first_fail['status']}：{first_fail['detail']}）")
                record["version_match"] = all(item["version_match"] for item in sample_records)
                record["artifact_match"] = all(item["artifact_match"] for item in sample_records)
                record["business"] = "UNVERIFIED"
            else:
                last = sample_records[-1]
                status = "INCOMPLETE"
                detail = f"末次采样出现单次异常（{last['status']}），未达到连续确认也未恢复，建议复核：{last['detail']}"
                record["version_match"] = all(item["version_match"] for item in sample_records)
                record["artifact_match"] = all(item["artifact_match"] for item in sample_records)
                record["business"] = "UNVERIFIED"
    except (OSError, ValueError) as exc:
        status, detail = "INCOMPLETE", str(exc)
    record["samples"] = sample_records
    record["canary"] = canary
    record.update(status=status, detail=detail)
    save(folder / "verification.json", record)
    report_lines = [
        "# 运行实例核验", "", f"**{status}** {detail}", "",
        f"- 环境 {environment}", f"- 目标提交 {record['commit']}",
        f"- 提交匹配 {record['version_match']}", f"- 产物匹配 {record['artifact_match']}",
        f"- 业务检查 {record['business']}",
    ]
    if samples > 1 and sample_records:
        report_lines.extend([
            "", "## 金丝雀采样明细", "",
            (f"- 采样统计 {canary['passed']}/{canary['total']} 通过，失败 {canary['failed']}，"
             f"最大连续失败 {canary['max_consecutive_failures']}，平均耗时 {canary['avg_latency_ms']} ms"),
            "",
            "| 序号 | 状态 | 耗时 (ms) | 提交匹配 | 产物匹配 | 业务检查 | 说明 |",
            "|---|---|---|---|---|---|---|",
        ])
        for item in sample_records:
            note = str(item["detail"]).replace("|", "\\|").replace("\n", " ")
            report_lines.append(
                f"| {item['index']} | {item['status']} | {item['elapsed_ms']} | "
                f"{item['version_match']} | {item['artifact_match']} | {item['business']} | {note} |"
            )
    report_lines.extend([
        "",
        "[发布前检查](../../preflight.md) · [核验记录](verification.json)", "",
        "仅核对该地址本次返回的观测，未执行部署。", "",
    ])
    (folder / "report.md").write_text("\n".join(report_lines), encoding="utf8")
    return record, folder
