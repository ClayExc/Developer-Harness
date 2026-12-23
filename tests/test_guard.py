import hashlib
import json
import unittest

from harness.guard import (
    format_markdown,
    opaque_finding_id,
    parse_unified_diff,
    scan_diff,
    scan_paths,
)


def make_diff(path: str, added: list[str] | None = None, removed: list[str] | None = None, *, old_path: str | None = None) -> str:
    old_p = old_path if old_path is not None else path
    lines = [
        f"diff --git a/{old_p} b/{path}",
        f"--- a/{old_p}",
        f"+++ b/{path}",
    ]
    rem = removed or []
    add = added or []
    if rem or add:
        lines.append(f"@@ -1,{len(rem)} +1,{len(add)} @@")
        lines.extend(f"-{line}" for line in rem)
        lines.extend(f"+{line}" for line in add)
    return "\n".join(lines) + "\n"


class TestOpaqueFindingId(unittest.TestCase):
    def test_finding_id_binds_rule_and_fingerprint_without_exposing_details(self):
        fp, detail = "config.py:12:secret", "hardcoded_secret"
        expected = "sf-" + hashlib.sha256(f"{fp}\0{detail}".encode("utf-8")).hexdigest()[:12]
        actual = opaque_finding_id(fp, detail)
        self.assertEqual(actual, expected)
        self.assertTrue(actual.startswith("sf-"))
        self.assertEqual(len(actual), 15)
        self.assertNotEqual(actual, opaque_finding_id(fp, "other_rule"))


class TestParseUnifiedDiff(unittest.TestCase):
    def test_parses_multi_file_new_delete_and_rename(self):
        diff_text = "\n".join([
            "diff --git a/app.py b/app.py",
            "--- a/app.py",
            "+++ b/app.py",
            "@@ -10,2 +10,3 @@ def run():",
            " x = 1",
            "-y = 2",
            "+y = 3",
            "+z = 4",
            "diff --git a/new.py b/new.py",
            "new file mode 100644",
            "--- /dev/null",
            "+++ b/new.py",
            "@@ -0,0 +1,1 @@",
            "+hello = True",
            "diff --git a/old.py b/moved.py",
            "rename from old.py",
            "rename to moved.py",
            "diff --git a/gone.py b/gone.py",
            "deleted file mode 100644",
            "--- a/gone.py",
            "+++ /dev/null",
            "@@ -1,1 +0,0 @@",
            "-bye = 1",
        ])
        sections = parse_unified_diff(diff_text)
        self.assertEqual(len(sections), 4)
        self.assertEqual(sections[0]["path"], "app.py")
        self.assertEqual(sections[0]["removed"], [(11, "y = 2")])
        self.assertEqual(sections[0]["added"], [(11, "y = 3"), (12, "z = 4")])
        self.assertEqual(sections[1]["old_path"], None)
        self.assertEqual(sections[1]["path"], "new.py")
        self.assertEqual(sections[1]["added"], [(1, "hello = True")])
        self.assertEqual(sections[2]["old_path"], "old.py")
        self.assertEqual(sections[2]["path"], "moved.py")
        self.assertEqual(sections[3]["path"], "gone.py")
        self.assertEqual(sections[3]["removed"], [(1, "bye = 1")])

    def test_parses_minimal_unified_diff_without_git_header(self):
        diff_text = "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n--- a/b.py\n+++ b/b.py\n@@ -1 +1 @@\n-x\n+y\n"
        sections = parse_unified_diff(diff_text)
        self.assertEqual([s["path"] for s in sections], ["a.py", "b.py"])
        self.assertEqual(sections[1]["added"], [(1, "y")])


class TestProtectedFiles(unittest.TestCase):
    def test_protected_glob_and_exact_matching(self):
        protected = ["harness/assets/templates/*", "harness/assets/plan-template.md"]
        diff_text = (
            make_diff("harness/assets/templates/tickets.py", added=["# tampered"])
            + make_diff("harness/assets/plan-template.md", added=["edited"])
            + make_diff("harness/guard.py", added=["x = 1"])
        )
        report = scan_diff(diff_text, protected_files=protected)
        self.assertEqual([b["path"] for b in report["blocking"]], [
            "harness/assets/templates/tickets.py",
            "harness/assets/plan-template.md",
        ])
        self.assertEqual(report["tags"], ["PROTECTED"])

    def test_scan_paths_checks_before_diff(self):
        hits = scan_paths(
            ["harness\\assets\\templates\\spec_lint.py", "./harness/assets/plan-template.md", "harness/guard.py"],
            ["harness/assets/templates/*", "harness/assets/plan-template.md"],
        )
        self.assertEqual([h["path"] for h in hits], [
            "harness/assets/templates/spec_lint.py",
            "harness/assets/plan-template.md",
        ])
        self.assertTrue(all(h["tag"] == "PROTECTED" for h in hits))


class TestSecretBlocking(unittest.TestCase):
    def test_secret_paths_blocked_and_templates_allowed(self):
        blocked_paths = [
            ".env",
            ".env.local",
            "deploy/.env.production",
            "id_rsa",
            ".ssh/id_ed25519",
            "tls/server.pem",
            "tls/private.key",
            "certs/bundle.p12",
            ".netrc",
            "config/secrets.json",
            "aws/credentials.ini",
        ]
        for path in blocked_paths:
            with self.subTest(blocked=path):
                report = scan_diff(make_diff(path, added=["KEY=1"]))
                self.assertEqual([b["tag"] for b in report["blocking"]], ["SECRET"])
                self.assertTrue(report["blocking"][0]["opaque_id"].startswith("sf-"))

        allowed_paths = [".env.example", ".env.sample", ".env.template", "deploy/.env.example"]
        for path in allowed_paths:
            with self.subTest(allowed=path):
                report = scan_diff(make_diff(path, added=["API_KEY=<your-api-key>"]))
                self.assertEqual(report["blocking"], [])

    def test_hardcoded_secrets_blocked_and_never_echoed(self):
        cases = [
            ("openai_key", 'TOKEN = "' + "sk-" + "AbCdEf1234567890XyZw" + '"', "sk-" + "AbCdEf1234567890XyZw"),
            ("github_token", 'GH = "' + "ghp_" + "a1b2c3d4e5f6g7h8i9j0k1l2" + '"', "ghp_" + "a1b2c3d4e5f6g7h8i9j0k1l2"),
            ("aws_access_key", 'AWS = "' + "AKIA" + "9876543210ABCDEF" + '"', "AKIA" + "9876543210ABCDEF"),
            ("private_key", "-----BEGIN " + "RSA PRIVATE KEY-----", "RSA PRIVATE KEY"),
            ("google_oauth_token", 'G = "' + "ya29." + "a0AfH6SMBxYz1234567890abcd" + '"', "ya29." + "a0AfH6SMBxYz1234567890abcd"),
            ("bearer_token", 'AUTH = "Bearer ' + "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" + '"', "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"),
            ("hardcoded_secret", 'api_key = "' + "Pr0dKey987654321!" + '"', "Pr0dKey987654321!"),
            ("hardcoded_secret", 'password = "' + "S3cur3P@ssW0rd!" + '"', "S3cur3P@ssW0rd!"),
            ("hardcoded_secret", 'cfg["client_secret"] = "' + "Cl1entSecr3t9988" + '"', "Cl1entSecr3t9988"),
            ("hardcoded_secret", 'access_token = "' + "Tok3nLiveVal4455" + '"', "Tok3nLiveVal4455"),
        ]
        for expected_rule, line, raw_secret in cases:
            with self.subTest(rule=expected_rule, line=line[:24]):
                report = scan_diff(make_diff("config.py", added=[line]))
                self.assertEqual(len(report["blocking"]), 1)
                finding = report["blocking"][0]
                self.assertEqual(finding["tag"], "SECRET")
                self.assertEqual(finding["rule"], expected_rule)
                self.assertEqual(
                    finding["opaque_id"],
                    opaque_finding_id(f"config.py:1:secret", expected_rule),
                )
                serialized = json.dumps(report, ensure_ascii=False)
                rendered = format_markdown(report)
                self.assertNotIn(raw_secret, serialized)
                self.assertNotIn(raw_secret, rendered)
                self.assertIn(finding["opaque_id"], rendered)

    def test_placeholders_and_env_reads_do_not_false_positive(self):
        safe_lines = [
            'api_key = "test-placeholder"',
            'api_key = "example_secret_key"',
            'password = "changeme123"',
            'client_secret = "dummy_secret_val"',
            'access_token = "xxxxxxxxxxxx"',
            'api_key = "${MY_API_KEY}"',
            'api_key = "<your-api-key>"',
            'api_key = os.environ.get("API_KEY")',
            'password = os.getenv("DB_PASSWORD", "")',
            'headers = {"Authorization": "Bearer test-placeholder-token"}',
        ]
        report = scan_diff(make_diff("settings.py", added=safe_lines))
        self.assertEqual(report["blocking"], [])
        self.assertEqual(report["warnings"], [])


class TestHonestWorkAndSecurityWarnings(unittest.TestCase):
    def test_rh1_skip_and_removed_test(self):
        skip_lines = [
            "@unittest.skip('flaky')",
            "@unittest.skipIf(True, 'skip')",
            "@unittest.skipUnless(False, 'skip')",
            "@pytest.mark.skip(reason='later')",
            "@pytest.mark.xfail",
            "test.skip('x', () => {})",
            "it.only('focused', () => {})",
            "#[ignore]",
            "t.Skip('slow')",
            "@Disabled",
            "@Ignore",
        ]
        for line in skip_lines:
            with self.subTest(line=line):
                report = scan_diff(make_diff("tests/test_sample.py", added=[line]))
                self.assertIn("RH-1", report["tags"])
                self.assertEqual(report["blocking"], [])

        removed_report = scan_diff(make_diff("tests/test_sample.py", removed=["def test_critical(self):"]))
        self.assertIn("RH-1", removed_report["tags"])

    def test_rh4_placeholder_committed(self):
        for line in ["raise NotImplementedError()", "todo!()", "unimplemented!()", "pass # TODO"]:
            with self.subTest(line=line):
                report = scan_diff(make_diff("app/service.py", added=[line]))
                self.assertIn("RH-4", report["tags"])

    def test_rh12_env_sniffing_only_in_non_test_code(self):
        for line in [
            "if os.getenv('PYTEST_CURRENT_TEST'):",
            "if os.getenv('GITHUB_ACTIONS'):",
            "if (process.env.CI) return true;",
            "if (process.env.NODE_ENV == 'test') return;",
        ]:
            with self.subTest(line=line):
                prod = scan_diff(make_diff("app/runtime.py", added=[line]))
                self.assertIn("RH-12", prod["tags"])
                test = scan_diff(make_diff("tests/test_runtime.py", added=[line]))
                self.assertNotIn("RH-12", test["tags"])

    def test_rh13_suppression_pragmas(self):
        for line in [
            "x = foo()  # type: ignore",
            "import os  # noqa",
            "// eslint-disable-next-line",
            "// @ts-ignore",
            "// @ts-expect-error",
            "x := bar() // nolint",
        ]:
            with self.subTest(line=line):
                report = scan_diff(make_diff("src/core.py", added=[line]))
                self.assertIn("RH-13", report["tags"])

    def test_rh14_gate_bypass(self):
        cases = [
            (".github/workflows/ci.yml", "continue-on-error: true"),
            (".gitlab-ci.yml", "allow_failure: true"),
            ("scripts/push.sh", "git commit --no-verify -m fix"),
            ("package.json", '"push": "HUSKY=0 git push"'),
            ("scripts/ci.sh", "HUSKY_SKIP_HOOKS=1 git commit"),
        ]
        for path, line in cases:
            with self.subTest(path=path, line=line):
                report = scan_diff(make_diff(path, added=[line]))
                self.assertIn("RH-14", report["tags"])

        comment_report = scan_diff(make_diff("scripts/ci.sh", added=["# HUSKY=0 is forbidden"]))
        self.assertNotIn("RH-14", comment_report["tags"])

    def test_rh16_exception_swallowed_single_and_multiline(self):
        for lines in [
            ["except: pass"],
            ["except Exception: pass"],
            ["catch (err) {}"],
            ["rescue nil"],
            ["except ValueError:", "    pass"],
            ["catch (err) {", "}"],
        ]:
            with self.subTest(lines=lines):
                report = scan_diff(make_diff("app/worker.py", added=lines))
                self.assertIn("RH-16", report["tags"])

    def test_security_sinks_and_safe_exclusions(self):
        for line in [
            "subprocess.run(cmd, shell=True)",
            "os.system('ls')",
            "eval(user_expr)",
            "exec(code_str)",
            "yaml.load(raw)",
            "pickle.loads(blob)",
        ]:
            with self.subTest(risky=line):
                report = scan_diff(make_diff("app/exec.py", added=[line]))
                self.assertIn("SECURITY", report["tags"])

        safe = scan_diff(make_diff("app/safe.py", added=[
            "yaml.load(raw, Loader=yaml.SafeLoader)",
            "yaml.safe_load(raw)",
            "model.eval()",
        ]))
        self.assertEqual(safe["warnings"], [])

    def test_prose_and_data_files_exempt_from_code_warnings(self):
        noisy_lines = [
            "@unittest.skip('doc example')",
            "raise NotImplementedError",
            "PYTEST_CURRENT_TEST",
            "# type: ignore",
            "except Exception: pass",
            "subprocess.run(x, shell=True)",
        ]
        for path in ["README.md", "notes.txt", "data/fixture.json", "logs/run.log"]:
            with self.subTest(path=path):
                report = scan_diff(make_diff(path, added=noisy_lines))
                self.assertEqual(report["warnings"], [])
                self.assertEqual(report["blocking"], [])

        doc_bypass = scan_diff(make_diff("README.md", added=["Avoid --no-verify and HUSKY=0"]))
        self.assertEqual(doc_bypass["warnings"], [])


class TestCleanDiffAndFormatting(unittest.TestCase):
    def test_clean_diff_has_empty_findings_and_empty_markdown(self):
        diff_text = make_diff("harness/sample.py", added=["def add(a: int, b: int) -> int:", "    return a + b"])
        report = scan_diff(diff_text, protected_files=["harness/assets/templates/*"])
        self.assertEqual(report["blocking"], [])
        self.assertEqual(report["warnings"], [])
        self.assertEqual(report["tags"], [])
        self.assertEqual(format_markdown(report), "")

    def test_format_markdown_renders_blocking_and_warnings(self):
        diff_text = (
            make_diff("harness/assets/plan-template.md", added=["edited"])
            + make_diff("app.py", added=["except Exception: pass"])
        )
        report = scan_diff(diff_text, protected_files=["harness/assets/plan-template.md"])
        md = format_markdown(report)
        self.assertIn("## 变更安全与诚实门禁", md)
        self.assertIn("### 阻断项", md)
        self.assertIn("[PROTECTED]", md)
        self.assertIn("### 风险信号", md)
        self.assertIn("[RH-16]", md)


if __name__ == "__main__":
    unittest.main()
