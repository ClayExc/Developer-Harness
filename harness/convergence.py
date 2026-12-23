"""Track unresolved findings and require current evidence for closure."""
import json

from .runner import fingerprint, read, save


class ReviewLedger:
    def __init__(self, root, resume=None):
        self.path = root / "reviews.json"
        self.rounds = []
        self.open = {}
        if resume and (resume / "reviews.json").is_file():
            previous = read(resume / "reviews.json")
            self.open = previous["open"]
        elif resume and (resume / "replay.json").is_file():
            # Older jobs could stop before persisting carried review issues.
            origin = read(resume / "team.json").get("resumed_from")
            if origin:
                from pathlib import Path
                self.open = read(Path(origin) / "reviews.json")["open"]
        self.carried = dict(self.open)
        if self.carried:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            save(self.path, dict(carried=self.carried, rounds=[], open=self.open))

    def prompt(self, role):
        prior = {key: issue["reason"] for key, issue in self.open.items() if issue["role"] == role}
        if not prior:
            return ""
        return ("\nRecheck each previous issue independently. Include a resolutions array in the JSON. "
                'Each fixed issue needs {"id":"prior ID","file":"exact relative path",'
                '"snippet":"verbatim nonempty substring from the current file","evidence":"why this fixes it"}. '
                "Omit unresolved IDs from resolutions and keep them blocking. Prior issues: "
                + json.dumps(prior, ensure_ascii=False))

    def record(self, tag, revision, receipt, decisions, files):
        closed, pending = {}, dict(self.open)
        fresh = {}
        for role, (count, verdict) in decisions.items():
            resolutions = verdict.get("resolutions", [])
            if not isinstance(resolutions, list):
                raise ValueError("审查解决记录必须为列表")
            for item in resolutions:
                if not isinstance(item, dict) or not all(isinstance(item.get(k), str) and item[k].strip()
                                                        for k in ("id", "file", "snippet", "evidence")):
                    raise ValueError("审查关闭记录缺少定位或依据")
                key = item["id"]
                if key not in pending or pending[key]["role"] != role:
                    raise ValueError(f"无权关闭或重复关闭问题 {key}")
                if (pending[key]["revision"] == revision or item["file"] not in files
                        or item["snippet"] not in files[item["file"]]):
                    raise ValueError(f"问题 {key} 缺少当前版本的有效证据")
                closed[key] = dict(**item, revision=revision, receipt=receipt)
                pending.pop(key)
            if count:
                reasons = verdict.get("blockers", [verdict["note"]] if count == 1 else [])
                if not isinstance(reasons, list) or len(reasons) != count or not all(
                        isinstance(msg, str) and msg.strip() for msg in reasons):
                    raise ValueError("阻塞明细与审查数量不一致")
                for reason in reasons:
                    key = role + "-" + fingerprint(" ".join(reason.casefold().split()))[:12]
                    if key in closed:
                        raise ValueError("同一轮中问题不能同时关闭和阻塞")
                    if key not in pending:
                        fresh[key] = dict(role=role, reason=reason, revision=revision)
        unchanged = bool(pending) and any(r["revision"] == revision for r in self.rounds)
        self.open = {**pending, **fresh}
        state = ("clean" if not self.open else "converging" if len(closed) > len(fresh)
                 else "churning" if self.rounds else "blocked")
        self.rounds.append(dict(tag=tag, revision=revision, receipt=receipt, closed=closed,
                                added=fresh, remaining=sorted(self.open), state=state,
                                responses={role: fingerprint(data) for role, (_, data) in decisions.items()}))
        save(self.path, dict(carried=self.carried, rounds=self.rounds, open=self.open))
        if unchanged:
            raise ValueError("相同候选版本仍存在未关闭问题，停止重复审查")
        return self.open


def verify_ledger(root, tag, result):
    ledger = read(root / "reviews.json")
    if not ledger["rounds"] or ledger["open"]:
        raise ValueError("仍有未关闭的审查问题")
    last = ledger["rounds"][-1]
    if (last["tag"] != tag or last["revision"] != fingerprint(result["files"])
            or last["receipt"] != result["id"] or last["state"] != "clean"):
        raise ValueError("审查记录与当前候选不匹配")
    for entry in ledger["rounds"]:
        for role in ("reviewer", "edge"):
            if entry["responses"].get(role) != fingerprint(read(root / f"{entry['tag']}-{role}.json")):
                raise ValueError("历轮审查意见发生变化")
    return fingerprint(ledger)
