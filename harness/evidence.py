"""验收证据与进程退出码分别核对。"""
import math
from xml.etree import ElementTree as ET

_NUMERIC_OPERATORS = frozenset({"gt", "gte", "lt", "lte"})
_OPERATORS = frozenset({
    "equals", "not_equals", "gt", "gte", "lt", "lte",
    "in", "not_in", "contains", "not_empty", "type",
})
_TYPES = frozenset({"bool", "int", "float", "number", "str", "list", "dict"})


class Incomplete(ValueError):
    """没有足够证据给出结论。"""


def _is_number(value):
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _strict_equal(left, right):
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_strict_equal(a, b) for a, b in zip(left, right))
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_strict_equal(left[k], right[k]) for k in left)
    return left == right


def _check_type(value, expected):
    if expected == "bool":
        return type(value) is bool
    if expected == "int":
        return type(value) is int
    if expected == "float":
        return type(value) is float
    if expected == "number":
        return _is_number(value)
    if expected == "str":
        return type(value) is str
    if expected == "list":
        return type(value) is list
    if expected == "dict":
        return type(value) is dict
    return False


def resolve_field(data, dotted):
    """按点分隔路径读取嵌套字典字段，拒绝空段。"""
    if not isinstance(dotted, str) or not dotted.strip() or any(not seg for seg in dotted.split(".")):
        raise Incomplete(f"无效断言字段路径: {dotted!r}")
    current = data
    for segment in dotted.split("."):
        if not isinstance(current, dict) or segment not in current:
            return False, None
        current = current[segment]
    return True, current


def _validate_rule(rule, section, index):
    if not isinstance(rule, dict):
        raise Incomplete(f"断言规则 {section}[{index}] 必须是对象")
    field = rule.get("field")
    if not isinstance(field, str) or not field.strip() or any(not seg for seg in field.split(".")):
        raise Incomplete(f"断言规则 {section}[{index}] 缺少有效的 field 路径")
    unknown = set(rule) - {"field", "label"} - _OPERATORS
    if unknown:
        names = ", ".join(sorted(unknown))
        raise Incomplete(f"断言规则 {section}[{index}] 包含不支持的字段: {names}")
    if "label" in rule:
        label = rule["label"]
        if not isinstance(label, str) or not label.strip():
            raise Incomplete(f"断言规则 {section}[{index}] 的 label 必须是非空字符串")
    ops = [key for key in rule if key in _OPERATORS]
    if len(ops) != 1:
        raise Incomplete(f"断言规则 {section}[{index}] 必须且只能包含一个操作符")
    op = ops[0]
    expected = rule[op]
    if op in _NUMERIC_OPERATORS and not _is_number(expected):
        raise Incomplete(f"断言规则 {section}[{index}] 的 {op} 必须为有效数值")
    if op in ("in", "not_in") and not isinstance(expected, list):
        raise Incomplete(f"断言规则 {section}[{index}] 的 {op} 必须为列表")
    if op == "not_empty" and expected is not True:
        raise Incomplete(f"断言规则 {section}[{index}] 的 not_empty 必须为 true")
    if op == "type" and (not isinstance(expected, str) or expected not in _TYPES):
        raise Incomplete(f"断言规则 {section}[{index}] 的 type 不支持 {expected!r}")
    normalized = {"field": field, op: expected}
    if "label" in rule:
        normalized["label"] = rule["label"]
    return normalized


def validate_assertions(spec):
    """校验声明式业务断言配置。"""
    if not isinstance(spec, dict):
        raise Incomplete("业务断言配置必须是 JSON 对象")
    extra = set(spec) - {"require", "degraded_when"}
    if extra:
        names = ", ".join(sorted(extra))
        raise Incomplete(f"业务断言配置包含不支持的顶层字段: {names}")
    require = spec.get("require")
    if not isinstance(require, list) or not require:
        raise Incomplete("业务断言配置缺少非空的 require 规则列表")
    if "degraded_when" in spec and not isinstance(spec["degraded_when"], list):
        raise Incomplete("业务断言配置的 degraded_when 必须是规则列表")
    degraded_when = spec.get("degraded_when", [])
    return {
        "require": [_validate_rule(rule, "require", i) for i, rule in enumerate(require)],
        "degraded_when": [_validate_rule(rule, "degraded_when", i) for i, rule in enumerate(degraded_when)],
    }


def _evaluate_rule(data, rule, *, strict_missing):
    field = rule["field"]
    op = next(key for key in rule if key in _OPERATORS)
    expected = rule[op]
    name = rule.get("label") or field
    found, value = resolve_field(data, field)
    if not found:
        if strict_missing:
            raise Incomplete(f"缺少观测字段 {field}")
        return False, ""
    if value is None:
        if op == "equals" and expected is None:
            return True, f"{name} ({field}=None)"
        if op == "in" and any(item is None for item in expected):
            return True, f"{name} ({field}=None)"
        if strict_missing:
            raise Incomplete(f"观测字段 {field} 为空")
        return False, ""
    if op == "equals":
        matched = _strict_equal(value, expected)
    elif op == "not_equals":
        matched = not _strict_equal(value, expected)
    elif op in _NUMERIC_OPERATORS:
        if not _is_number(value):
            if strict_missing:
                raise Incomplete(f"观测字段 {field} 类型不兼容，期望数值，实际为 {type(value).__name__}")
            return False, ""
        if op == "gt":
            matched = value > expected
        elif op == "gte":
            matched = value >= expected
        elif op == "lt":
            matched = value < expected
        else:
            matched = value <= expected
    elif op == "in":
        matched = any(_strict_equal(value, item) for item in expected)
    elif op == "not_in":
        matched = not any(_strict_equal(value, item) for item in expected)
    elif op == "contains":
        if isinstance(value, str):
            if not isinstance(expected, str):
                if strict_missing:
                    raise Incomplete(f"观测字段 {field} 为字符串，contains 目标必须是字符串")
                return False, ""
            matched = expected in value
        elif isinstance(value, list):
            matched = any(_strict_equal(item, expected) for item in value)
        elif isinstance(value, dict):
            matched = isinstance(expected, str) and expected in value
        else:
            if strict_missing:
                raise Incomplete(f"观测字段 {field} 类型 {type(value).__name__} 不支持 contains")
            return False, ""
    elif op == "not_empty":
        if not isinstance(value, (str, list, dict)):
            if strict_missing:
                raise Incomplete(f"观测字段 {field} 类型 {type(value).__name__} 不支持 not_empty")
            return False, ""
        matched = len(value) > 0
    else:
        matched = _check_type(value, expected)
    return matched, f"{name} ({field}={value!r}, 规则 {op} {expected!r})"


def evaluate_assertions(data, spec, version=None):
    """按声明式业务断言评估观测载荷，区分缺失(INCOMPLETE)与业务降级(DEGRADED)。"""
    validated = validate_assertions(spec)
    if not isinstance(data, dict):
        raise Incomplete("观测数据必须是 JSON 对象")
    if version is not None:
        if not data.get("version"):
            raise Incomplete("缺少运行版本")
        if data["version"] != version:
            return "VERSION_MISMATCH", f"运行版本 {data['version']}，目标版本 {version}"
    for rule in validated["degraded_when"]:
        matched, desc = _evaluate_rule(data, rule, strict_missing=False)
        if matched:
            return "DEGRADED", f"命中降级条件: {desc}"
    failed = None
    for rule in validated["require"]:
        matched, desc = _evaluate_rule(data, rule, strict_missing=True)
        if not matched and failed is None:
            failed = desc
    if failed is not None:
        return "DEGRADED", f"业务断言未通过: {failed}"
    count = len(validated["require"])
    if version is not None:
        return "PASS", f"版本与全部 {count} 项业务断言通过"
    return "PASS", f"全部 {count} 项业务断言通过"


def junit(path, required):
    root = ET.parse(path).getroot()
    cases = list(root.iter("testcase"))
    if not cases or root.tag not in ("testsuites", "testsuite"):
        raise Incomplete("JUnit 没有可核验用例")
    names = [f"{c.get('classname', '')}::{c.get('name', '')}" for c in cases]
    for name in required:
        if names.count(name) != 1:
            raise Incomplete(f"必跑用例缺失或重复 {name}")
    for case, name in zip(cases, names):
        if not case.get("name"):
            raise Incomplete("JUnit 缺失用例名称")
        for tag in ("error", "failure", "skipped"):
            if case.find(tag) is not None:
                raise Incomplete(f"{name} {tag}")
    for suite in root.iter():
        if suite.tag in ("testsuite", "testsuites"):
            if any(int(suite.get(k, "0")) for k in ("errors", "failures", "skipped")):
                raise Incomplete("JUnit 汇总含未通过项")
            if "tests" in suite.attrib and int(suite.get("tests")) != len(list(suite.iter("testcase"))):
                raise Incomplete("JUnit 用例总数不一致")
    return names


def health(data, version, document):
    """核验一次实际查询。单次成功不能证明曾经发生过超时。"""
    if not isinstance(data, dict) or not data.get("version"):
        raise Incomplete("缺少运行版本")
    if data["version"] != version:
        return "VERSION_MISMATCH", f"运行版本 {data['version']}，目标版本 {version}"
    if data.get("cache_hit") is not False:
        raise Incomplete("缓存状态未知或命中缓存")
    if type(data.get("candidates")) is not int or data["candidates"] < 1:
        raise Incomplete("无有效候选")
    if not isinstance(data.get("documents"), list) or document not in data["documents"]:
        raise Incomplete(f"未命中指定文档 {document}")
    calls = data.get("calls")
    if type(calls) is not int or calls < 0 or "reason" not in data:
        raise Incomplete("缺少有效调用次数或原因字段")
    if data.get("applied") is True and calls > 0 and data["reason"] is None:
        return "PASS", "版本匹配，本次查询实际调用并使用精排"
    if data.get("applied") is False and data["reason"] in ("timeout", "error", "fallback", "circuit_open"):
        return "DEGRADED", f"本次查询未使用精排，原因 {data['reason']}"
    raise Incomplete("精排观测缺失或冲突")
