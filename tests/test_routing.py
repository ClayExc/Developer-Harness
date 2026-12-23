from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from harness.guard import scan_diff
from harness.integrations import route


class DeterministicRoutingTests(unittest.TestCase):
    def assertValidReasons(self, result):
        self.assertIsInstance(result.get("reasons"), list)
        self.assertTrue(result["reasons"], f"expected non-empty reasons: {result}")
        self.assertTrue(all(isinstance(item, str) and item.strip() for item in result["reasons"]))

    def test_backward_compatible_route_modes_and_validation(self):
        rev = route({"mode": "review", "requirement": "审查接口文档"})
        self.assertEqual(rev["provider"], "local")
        self.assertEqual(rev["tier"], "LIGHT")
        self.assertValidReasons(rev)
        self.assertTrue(any("review" in r or "审查" in r for r in rev["reasons"]))

        dev = route({"requirement": "补充字符串格式化工具"})
        self.assertEqual(dev["provider"], "local")
        self.assertEqual(dev["tier"], "STANDARD")
        self.assertValidReasons(dev)

        qa = route({"mode": "qa", "requirement": "运行冒烟用例"})
        self.assertEqual(qa["provider"], "local")
        self.assertEqual(qa["tier"], "STANDARD")
        self.assertValidReasons(qa)
        self.assertTrue(any("qa" in r for r in qa["reasons"]))

        with self.assertRaisesRegex(ValueError, "mode"):
            route({"mode": "invalid", "requirement": "非法模式"})

    def test_external_router_compatibility(self):
        with TemporaryDirectory() as tmp:
            router_no_reasons = Path(tmp) / "router_plain.py"
            router_no_reasons.write_text(
                "def resolve_lifecycle_policy(req, kind, scope, domains, readonly):\n"
                "    return {'depth_tier': 'STRICT' if 'critical' in req else 'LIGHT'}\n",
                encoding="utf8",
            )
            res = route({"mode": "development", "requirement": "critical path check"}, router_no_reasons)
            self.assertEqual(res["provider"], "external")
            self.assertEqual(res["tier"], "STRICT")
            self.assertValidReasons(res)

            router_with_reasons = Path(tmp) / "router_reasons.py"
            router_with_reasons.write_text(
                "def resolve_lifecycle_policy(req, kind, scope, domains, readonly):\n"
                "    return {'depth_tier': 'STANDARD', 'reasons': ['外部策略命中默认档位']}\n",
                encoding="utf8",
            )
            res2 = route({"mode": "qa", "requirement": "常规验证"}, router_with_reasons)
            self.assertEqual(res2["provider"], "external")
            self.assertEqual(res2["tier"], "STANDARD")
            self.assertEqual(res2["reasons"], ["外部策略命中默认档位"])

    def test_pure_docs_changed_files_fast_path_and_mixed_fallback(self):
        task = {"mode": "development", "requirement": "补充使用指南"}
        clean_guard = scan_diff("")

        res_docs = route(task, changed_files=["README.md", "docs/guide.md"], guard_report=clean_guard)
        self.assertEqual(res_docs["provider"], "local")
        self.assertEqual(res_docs["tier"], "LIGHT")
        self.assertValidReasons(res_docs)
        self.assertTrue(any("文档" in r for r in res_docs["reasons"]))

        all_doc_exts = [
            "README.MD",
            "docs/page.mdx",
            "CHANGELOG.markdown",
            "notes.txt",
            "docs/api.rst",
            "manual\\intro.adoc",
        ]
        res_exts = route(task, changed_files=all_doc_exts)
        self.assertEqual(res_exts["tier"], "LIGHT")
        self.assertValidReasons(res_exts)

        res_mixed = route(task, changed_files=["README.md", "app.py"], guard_report=clean_guard)
        self.assertEqual(res_mixed["tier"], "STANDARD")
        self.assertValidReasons(res_mixed)

        res_empty = route(task, changed_files=[], guard_report=clean_guard)
        self.assertEqual(res_empty["tier"], "STANDARD")
        self.assertValidReasons(res_empty)

        benign_guard = {
            "blocking": [],
            "warnings": [{"tag": "RH-4", "path": "README.md", "rule": "placeholder", "detail": "占位"}],
            "tags": ["RH-4"],
        }
        res_doc_warn = route(task, changed_files=["README.md"], guard_report=benign_guard)
        self.assertEqual(res_doc_warn["tier"], "STANDARD")
        self.assertValidReasons(res_doc_warn)

    def test_pure_docs_with_secret_guard_finding_escalates_to_strict(self):
        task = {"mode": "development", "requirement": "更新示例文档"}
        raw_secret = "ghp_" + "a1b2c3d4e5f6g7h8i9j0k1l2"
        diff = (
            "diff --git a/README.md b/README.md\n"
            "--- a/README.md\n"
            "+++ b/README.md\n"
            "@@ -1 +1 @@\n"
            "-old doc\n"
            f"+token = {raw_secret}\n"
        )
        guard_report = scan_diff(diff)
        res = route(task, changed_files=["README.md"], guard_report=guard_report)
        self.assertEqual(res["provider"], "local")
        self.assertEqual(res["tier"], "STRICT")
        self.assertValidReasons(res)
        self.assertTrue(any("SECRET" in r for r in res["reasons"]))

        protected_report = scan_diff(
            "diff --git a/README.md b/README.md\n"
            "--- a/README.md\n"
            "+++ b/README.md\n"
            "@@ -1 +1 @@\n"
            "-a\n"
            "+b\n",
            protected_files=["README.md"],
        )
        res_protected = route(task, changed_files=["README.md"], guard_report=protected_report)
        self.assertEqual(res_protected["tier"], "STRICT")
        self.assertTrue(any("PROTECTED" in r for r in res_protected["reasons"]))

    def test_high_risk_guard_tags_escalate_while_benign_tags_stay_standard(self):
        task = {"mode": "development", "requirement": "优化日志格式"}

        for tag in ("SECURITY", "RH-1", "RH-14", "RH-16"):
            report = {
                "blocking": [],
                "warnings": [{"tag": tag, "path": "app.py", "rule": "sample", "detail": "sample"}],
                "tags": [tag],
            }
            res = route(task, changed_files=["app.py"], guard_report=report)
            self.assertEqual(res["tier"], "STRICT", f"expected STRICT for {tag}")
            self.assertValidReasons(res)
            self.assertTrue(any(tag in r for r in res["reasons"]))

        # Verify via real scan_diff outputs for RH-16 and SECURITY
        swallow_report = scan_diff(
            "diff --git a/app.py b/app.py\n"
            "--- a/app.py\n"
            "+++ b/app.py\n"
            "@@ -1 +1,3 @@\n"
            "-x = 1\n"
            "+try:\n"
            "+    x = 1\n"
            "+except Exception: pass\n"
        )
        self.assertEqual(route(task, guard_report=swallow_report)["tier"], "STRICT")

        benign_report = scan_diff(
            "diff --git a/app.py b/app.py\n"
            "--- a/app.py\n"
            "+++ b/app.py\n"
            "@@ -1 +1,2 @@\n"
            "-x = 1\n"
            "+x = 1  # type: ignore\n"
            "+raise NotImplementedError()\n"
        )
        self.assertEqual(sorted(benign_report["tags"]), ["RH-13", "RH-4"])
        res_benign = route(task, changed_files=["app.py"], guard_report=benign_report)
        self.assertEqual(res_benign["tier"], "STANDARD")
        self.assertValidReasons(res_benign)
        self.assertTrue(any("RH-4" in r and "RH-13" in r for r in res_benign["reasons"]))

    def test_cross_repo_and_release_tasks_escalate_to_strict(self):
        cross_repo_task = {
            "mode": "development",
            "requirement": "同步公共类型定义",
            "repositories": {"api": ["pytest"], "web": ["npm", "test"]},
        }
        res_repo = route(cross_repo_task)
        self.assertEqual(res_repo["tier"], "STRICT")
        self.assertValidReasons(res_repo)
        self.assertTrue(any("跨仓库" in r or "repositories" in r for r in res_repo["reasons"]))

        release_task = {
            "mode": "development",
            "requirement": "核对构建产物清单",
            "release": {"build": ["python", "-m", "build"]},
        }
        res_rel = route(release_task)
        self.assertEqual(res_rel["tier"], "STRICT")
        self.assertValidReasons(res_rel)
        self.assertTrue(any("发布" in r or "release" in r for r in res_rel["reasons"]))

    def test_review_mode_stays_light_unless_guard_escalates(self):
        # Read-only review mentioning high-risk keywords / release / repositories stays LIGHT
        review_task = {
            "mode": "review",
            "requirement": "审查生产环境 auth 权限与支付发布方案",
            "repositories": {"api": ["pytest"], "web": ["npm", "test"]},
            "release": {"build": ["make"]},
        }
        res_review = route(review_task)
        self.assertEqual(res_review["tier"], "LIGHT")
        self.assertValidReasons(res_review)

        # Unless guard_report explicitly detects blocking or high-risk signal
        guard_high_risk = {
            "blocking": [],
            "warnings": [{"tag": "SECURITY", "path": "svc.py", "rule": "eval_call", "detail": "eval()"}],
            "tags": ["SECURITY"],
        }
        res_review_strict = route(review_task, guard_report=guard_high_risk)
        self.assertEqual(res_review_strict["tier"], "STRICT")
        self.assertValidReasons(res_review_strict)
        self.assertTrue(any("SECURITY" in r for r in res_review_strict["reasons"]))

    def test_requirement_high_risk_keywords_and_word_boundaries(self):
        # False-trigger resistance: substring inside ordinary English words must stay STANDARD
        benign_requirements = [
            "Update author bio formatting",
            "Render costume gallery thumbnails",
            "Add middleware metrics logger",
            "Document bug reproduction steps",
            "优化列表排序与分页展示",
        ]
        for req in benign_requirements:
            res = route({"mode": "development", "requirement": req})
            self.assertEqual(res["tier"], "STANDARD", f"unexpected escalation for: {req} -> {res}")
            self.assertValidReasons(res)

        # Positive English keywords (including uppercase and mixed Chinese/English)
        en_cases = [
            ("Fix auth session timeout", "auth"),
            ("Integrate OAuth2 login flow", "oauth"),
            ("Validate JWT signature", "jwt"),
            ("Rotate api_token cache", "token"),
            ("Load secret from vault", "secret"),
            ("Enforce password complexity", "password"),
            ("Handle payment webhook retries", "payment"),
            ("Fix billing invoice rounding", "billing"),
            ("Run schema migration script", "migration"),
            ("Apply DDL index update", "ddl"),
            ("Prepare deploy health check", "deploy"),
            ("Fix production timeout alert", "production"),
            ("Cut release candidate tarball", "release"),
            ("修复auth拦截器边界", "auth"),
        ]
        for req, expected_kw in en_cases:
            res = route({"mode": "development", "requirement": req})
            self.assertEqual(res["tier"], "STRICT", f"expected STRICT for: {req}")
            self.assertValidReasons(res)
            self.assertTrue(
                any(expected_kw in r for r in res["reasons"]),
                f"expected keyword {expected_kw!r} in reasons {res['reasons']}",
            )

        # Positive Chinese keywords
        zh_terms = [
            "权限", "认证", "鉴权", "支付", "资金", "退款",
            "加密", "密钥", "密码", "数据库迁移", "发版", "发布", "生产",
        ]
        for term in zh_terms:
            res = route({"mode": "development", "requirement": f"完善{term}流程校验"})
            self.assertEqual(res["tier"], "STRICT", f"expected STRICT for Chinese term: {term}")
            self.assertValidReasons(res)
            self.assertTrue(
                any(term in r for r in res["reasons"]),
                f"expected term {term!r} in reasons {res['reasons']}",
            )


if __name__ == "__main__":
    unittest.main()
