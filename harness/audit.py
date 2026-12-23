"""Verify that review evidence belongs to the tested source snapshot."""
from hashlib import sha256
from pathlib import Path

from .runner import evidence_files, fingerprint, read
from .convergence import verify_ledger
from .verdict import parse_verdict
from .workflow import Workflow


def bind(root, tag, candidate):
    """Bind review inputs to both independent responses before write-back."""
    result = read(candidate / "result.json")
    stages = {}
    for role in ("reviewer", "edge"):
        data = read(root / f"{tag}-{role}.json")
        if parse_verdict(data.get("gate"))[0] or not data.get("note"):
            raise ValueError(f"{role} 未给出无阻塞的审查依据")
        stages[role] = fingerprint(data)
    if result["status"] != "PASS" or result["evidence"] != evidence_files(candidate):
        raise ValueError("候选版本未通过检查或证据不完整")
    board = root / "modules.json"
    if (root / "reviews.json").is_file():
        stages["history"] = verify_ledger(root, tag, result)
    if board.is_file():
        graph = read(board)
        for key, item in graph["tasks"].items():
            if item["status"] != "SUCCEEDED" or item["output"] != fingerprint(read(root / f"module-{key}.json")):
                raise ValueError(f"模块交付证据无效 {key}")
        stages["modules"] = fingerprint(graph)
    return dict(tag=tag, stages=stages, candidate=result["id"], result=fingerprint(result),
                patch=sha256((root / f"{tag}.patch").read_bytes()).hexdigest(),
                files=fingerprint(result["files"]))


def audit(root):
    team = read(root / "team.json")
    if team["status"] != "ACCEPTED":
        raise ValueError("尚无通过记录")
    receipt = team.get("receipt")
    if not receipt:
        raise ValueError("此任务没有绑定审查记录，需重新运行")
    tag = receipt["tag"]
    candidate = root / ".harness/candidate.json" / receipt["candidate"]
    if bind(root, tag, candidate) != receipt:
        raise ValueError("审查输入或输出发生变化")
    stages = read(root / f"{tag}-workers.json")
    for role in ("test", "reviewer", "edge", "retest"):
        if stages.get(role, {}).get("status") != "SUCCEEDED":
            raise ValueError(f"未完成 {role}")
    flow = Workflow(root / "task.json")
    result, out = flow.latest()
    expected = read(candidate / "result.json")
    acceptance = read(out / "acceptance.json")
    review = read(out / "review.json")
    if (acceptance.get("status") != "ACCEPTED" or acceptance.get("review") != review
            or acceptance.get("run_id") != result["id"] or Path(team["acceptance"]) != out / "acceptance.json"
            or review.get("binding") != fingerprint(result) or review["verdict"] != "approve"
            or result["status"] != "PASS" or result["files"] != expected["files"]
            or result.get("tests_ran") != expected["tests_ran"]
            or result.get("suites") != expected.get("suites")
            or sha256((out / "change.patch").read_bytes()).hexdigest() != receipt["patch"]):
        raise ValueError("验收记录、候选版本和复测结果不一致")
    flow.current(result)
    return out / "acceptance.json"
