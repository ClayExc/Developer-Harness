"""Parse structured verdicts and reject conflicting review decisions."""
import re


def parse_verdict(output):
    if not isinstance(output, str):
        raise ValueError("缺少 REVIEW_VERDICT")
    attempts = set()
    fence = None
    for raw in output.splitlines():
        line = raw.strip()
        match = re.match(r"^(\x60{3,}|~{3,})", line)
        if match and fence in (None, line[0]):
            fence = None if fence else line[0]
            continue
        if fence:
            continue
        line = re.sub(r"^(?:[-*>]\s+|\d+[.)]\s+|#+\s+)", "", line)
        line = re.sub(r"^\*\*REVIEW_VERDICT:\*\*", "REVIEW_VERDICT:", line)
        if re.match(r"^REVIEW_VERDICT\s*(?:[:=]|blocking\b)", line, re.I):
            attempts.add(line)
    if len(attempts) != 1:
        raise ValueError("审查缺少唯一 REVIEW_VERDICT")
    match = re.fullmatch(r"REVIEW_VERDICT:\s*blocking=(\d+)(?:\s+at=(\S+))?", attempts.pop())
    if not match:
        raise ValueError("审查阻塞标记格式错误")
    blocking = int(match[1])
    locations = match[2].split(",") if match[2] else []
    if (blocking > 99 or len(locations) > blocking
            or any(not re.fullmatch(r"[\w./-]+:\d+", loc) for loc in locations)):
        raise ValueError("审查阻塞数量或位置无效")
    return blocking, locations
