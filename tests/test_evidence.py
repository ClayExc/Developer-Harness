import unittest

from harness.evidence import (
    Incomplete,
    evaluate_assertions,
    resolve_field,
    validate_assertions,
)


class AssertionsTest(unittest.TestCase):
    def test_validate_assertions_valid_and_invalid_schemas(self):
        spec = {
            "require": [
                {"field": "status", "equals": "ok", "label": "服务状态"},
                {"field": "mode", "not_equals": "mock"},
                {"field": "metrics.latency_ms", "lte": 500},
                {"field": "metrics.qps", "gt": 0},
                {"field": "metrics.score", "gte": 0.8},
                {"field": "metrics.errors", "lt": 5},
                {"field": "region", "in": ["cn", "us"]},
                {"field": "env_flag", "not_in": ["broken"]},
                {"field": "items", "contains": "doc-1"},
                {"field": "items", "not_empty": True},
                {"field": "metrics.latency_ms", "type": "number"},
            ],
            "degraded_when": [
                {"field": "fallback", "equals": True, "label": "已触发回退"},
                {"field": "reason", "in": ["timeout", "circuit_open", "degraded"]},
            ],
        }
        validated = validate_assertions(spec)
        self.assertEqual(len(validated["require"]), 11)
        self.assertEqual(len(validated["degraded_when"]), 2)

        invalid_specs = [
            "not-a-dict",
            {},
            {"require": []},
            {"require": [{"field": "a", "equals": 1}], "extra": []},
            {"require": [{"field": "a", "equals": 1}], "degraded_when": "bad"},
            {"require": ["not-a-rule"]},
            {"require": [{"field": "", "equals": 1}]},
            {"require": [{"field": "a..b", "equals": 1}]},
            {"require": [{"field": ".a", "equals": 1}]},
            {"require": [{"field": "a.", "equals": 1}]},
            {"require": [{"field": "a"}]},
            {"require": [{"field": "a", "equals": 1, "gt": 0}]},
            {"require": [{"field": "a", "equals": 1, "unknown": True}]},
            {"require": [{"field": "a", "equals": 1, "label": ""}]},
            {"require": [{"field": "a", "gt": True}]},
            {"require": [{"field": "a", "lte": False}]},
            {"require": [{"field": "a", "lt": "10"}]},
            {"require": [{"field": "a", "gte": float("nan")}]},
            {"require": [{"field": "a", "in": "abc"}]},
            {"require": [{"field": "a", "not_in": {"x": 1}}]},
            {"require": [{"field": "a", "not_empty": False}]},
            {"require": [{"field": "a", "not_empty": 1}]},
            {"require": [{"field": "a", "type": "object"}]},
        ]
        for bad in invalid_specs:
            with self.subTest(bad=bad):
                with self.assertRaises(Incomplete):
                    validate_assertions(bad)

    def test_resolve_field(self):
        payload = {"a": {"b": {"c": 42}, "empty": None}, "flat": "ok"}
        self.assertEqual(resolve_field(payload, "flat"), (True, "ok"))
        self.assertEqual(resolve_field(payload, "a.b.c"), (True, 42))
        self.assertEqual(resolve_field(payload, "a.empty"), (True, None))
        self.assertEqual(resolve_field(payload, "a.missing"), (False, None))
        self.assertEqual(resolve_field(payload, "a.empty.deeper"), (False, None))
        self.assertEqual(resolve_field(payload, "flat.sub"), (False, None))
        for bad in ("", "   ", ".a", "a.", "a..b", 123):
            with self.subTest(bad=bad):
                with self.assertRaises(Incomplete):
                    resolve_field(payload, bad)

    def test_evaluate_assertions_pass_and_version_handling(self):
        spec = {
            "require": [
                {"field": "status", "equals": "ok"},
                {"field": "metrics.latency_ms", "lte": 500},
                {"field": "items", "contains": "doc-1"},
                {"field": "cache_hit", "equals": False},
                {"field": "error", "equals": None},
            ],
            "degraded_when": [
                {"field": "fallback", "equals": True},
            ],
        }
        data = {
            "version": "v2.0",
            "status": "ok",
            "metrics": {"latency_ms": 120.5},
            "items": ["doc-1", "doc-2"],
            "cache_hit": False,
            "error": None,
        }
        status, detail = evaluate_assertions(data, spec, version="v2.0")
        self.assertEqual(status, "PASS")
        self.assertEqual(detail, "版本与全部 5 项业务断言通过")

        status_no_ver, detail_no_ver = evaluate_assertions(data, spec)
        self.assertEqual(status_no_ver, "PASS")
        self.assertEqual(detail_no_ver, "全部 5 项业务断言通过")

        status_mis, detail_mis = evaluate_assertions(data, spec, version="v3.0")
        self.assertEqual(status_mis, "VERSION_MISMATCH")
        self.assertIn("v2.0", detail_mis)

        no_ver = dict(data)
        del no_ver["version"]
        with self.assertRaisesRegex(Incomplete, "缺少运行版本"):
            evaluate_assertions(no_ver, spec, version="v2.0")

        with self.assertRaises(Incomplete):
            evaluate_assertions(["not", "dict"], spec)

    def test_all_operators_and_bool_int_strictness(self):
        # All type checks
        type_payload = {
            "b": True, "i": 3, "f": 1.5, "n1": 2, "n2": 2.5,
            "s": "hello", "l": [1, 2], "d": {"k": "v"},
        }
        type_spec = {
            "require": [
                {"field": "b", "type": "bool"},
                {"field": "i", "type": "int"},
                {"field": "f", "type": "float"},
                {"field": "n1", "type": "number"},
                {"field": "n2", "type": "number"},
                {"field": "s", "type": "str"},
                {"field": "l", "type": "list"},
                {"field": "d", "type": "dict"},
                {"field": "s", "contains": "ell"},
                {"field": "d", "contains": "k"},
                {"field": "s", "not_empty": True},
                {"field": "l", "not_empty": True},
                {"field": "d", "not_empty": True},
                {"field": "i", "not_equals": 4},
                {"field": "i", "in": [1, 3, 5]},
                {"field": "i", "not_in": [2, 4]},
                {"field": "i", "gt": 2},
                {"field": "i", "gte": 3},
                {"field": "i", "lt": 4},
                {"field": "i", "lte": 3},
            ]
        }
        self.assertEqual(evaluate_assertions(type_payload, type_spec)[0], "PASS")

        # Strict bool vs int/number separation
        for rule, payload in [
            ({"field": "v", "type": "int"}, {"v": True}),
            ({"field": "v", "type": "number"}, {"v": False}),
            ({"field": "v", "equals": 1}, {"v": True}),
            ({"field": "v", "equals": 0}, {"v": False}),
            ({"field": "v", "equals": True}, {"v": 1}),
            ({"field": "v", "in": [1, 2]}, {"v": True}),
            ({"field": "v", "in": [True]}, {"v": 1}),
            ({"field": "v", "contains": 1}, {"v": [True]}),
            ({"field": "v", "contains": True}, {"v": [1]}),
            ({"field": "v", "not_empty": True}, {"v": []}),
            ({"field": "v", "not_empty": True}, {"v": ""}),
            ({"field": "v", "not_empty": True}, {"v": {}}),
        ]:
            with self.subTest(rule=rule, payload=payload):
                status, _ = evaluate_assertions(payload, {"require": [rule]})
                self.assertEqual(status, "DEGRADED")

        # Numeric comparisons must reject bool and non-numeric as Incomplete
        for op in ("gt", "gte", "lt", "lte"):
            for bad_val in (True, False, "10"):
                with self.subTest(op=op, bad_val=bad_val):
                    with self.assertRaises(Incomplete):
                        evaluate_assertions({"v": bad_val}, {"require": [{"field": "v", op: 1}]})

        # Missing or null required fields raise Incomplete
        for payload in ({}, {"status": None}, {"metrics": {}}):
            with self.subTest(payload=payload):
                with self.assertRaises(Incomplete):
                    evaluate_assertions(payload, {"require": [{"field": "status", "equals": "ok"}]})

    def test_degraded_when_precedence_and_optional_absence(self):
        spec = {
            "require": [
                {"field": "status", "equals": "ok"},
                {"field": "metrics.latency_ms", "lte": 500},
            ],
            "degraded_when": [
                {"field": "fallback", "equals": True, "label": "熔断降级"},
                {"field": "reason", "in": ["timeout", "circuit_open"]},
            ],
        }
        # degraded_when fires even when require fields are absent
        status, detail = evaluate_assertions({"fallback": True}, spec)
        self.assertEqual(status, "DEGRADED")
        self.assertIn("熔断降级", detail)

        status2, detail2 = evaluate_assertions({"reason": "circuit_open"}, spec)
        self.assertEqual(status2, "DEGRADED")
        self.assertIn("circuit_open", detail2)

        # Absent degraded_when fields do not block PASS
        status3, _ = evaluate_assertions({"status": "ok", "metrics": {"latency_ms": 100}}, spec)
        self.assertEqual(status3, "PASS")

        # Require failure when field is present -> DEGRADED
        status4, detail4 = evaluate_assertions({"status": "ok", "metrics": {"latency_ms": 900}}, spec)
        self.assertEqual(status4, "DEGRADED")
        self.assertIn("metrics.latency_ms", detail4)


if __name__ == "__main__":
    unittest.main()
