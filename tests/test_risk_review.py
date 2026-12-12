"""Synthetic-only regression coverage. These tests never contact a real service."""

import base64
import copy
import io
import json
from pathlib import Path
import shutil
import unittest
from unittest.mock import MagicMock, Mock, patch
import urllib.error

from scripts import risk_github as api
from scripts import risk_policy as policy
from scripts import risk_review as engine

HEAD = "a" * 40
BASE = "b" * 40
OTHER = "c" * 40
BLOB = "d" * 40
ENV = {
    "GITHUB_TOKEN": "synthetic-github-key",
    "GITHUB_REPOSITORY": "example/project",
    "AIVAR_API_KEY": "synthetic-model-key",
    "AIVAR_BASE_URL": "https://model.invalid/v1/",
    "AIVAR_MODEL": "synthetic-model",
    "PR_NUMBER": "1",
}


def provenance_fixture(sha=HEAD):
    return {
        "repository": "example/project", "workflow_id": 100,
        "workflow_path": ".github/workflows/ci.yml", "workflow_name": "CI",
        "run_id": 200, "run_attempt": 1, "run_head_sha": sha,
        "run_status": "completed", "run_conclusion": "success",
        "suite_id": 300, "suite_head_sha": sha, "app_slug": "github-actions",
        "check_run_id": "9", "job_id": 400, "job_head_sha": sha,
        "job_status": "completed", "job_conclusion": "success",
    }


def context_fixture():
    return {
        "repository": "example/project",
        "pr": {
            "number": 1, "title": "Synthetic text change", "body": "Test data only",
            "head_sha": HEAD, "base_sha": BASE, "merge_sha": None,
            "changed_files": [{"filename": "frontend/app.js", "changes": 2,
                               "additions": 1, "deletions": 1,
                               "patch": "@@ -1 +1 @@\n-old\n+new"}],
        },
        "sources": {HEAD: {"frontend/app.js": "new\n", "frontend/app.test.js": "assert.ok(result)\n"}, BASE: {"frontend/app.js": "old\n"}},
        "reviews": [{"id": 1, "is_copilot_code_review": True,
                     "user": {"login": "copilot", "type": "Bot"},
                     "commit_id": HEAD, "state": "COMMENTED",
                     "submitted_at": "2026-12-11T09:00:00Z", "body": ""}],
        "review_comments": [], "issue_comments": [], "threads": [],
        "ci": [{"kind": "check", "id": "9", "sha": HEAD, "name": "Tests",
                "state": "PASS", "status": "completed", "conclusion": "success",
                "app_id": 1, "test_provenance": provenance_fixture()}],
    }


def answer_fixture():
    code = {"path": "frontend/app.js", "line": 1, "commit_sha": HEAD}
    questions = {
        name: {"status": "PASS", "reason": "Synthetic evidence is sufficient.",
               "references": [copy.deepcopy(code)]}
        for name in ("q1", "q2", "q3", "q4", "q5")
    }
    questions["q1"]["references"] = [{"kind": "review", "id": "1"}]
    questions["q4"]["references"] = [{"kind": "check", "id": "9"}, {**code, "path": "frontend/app.test.js"}]
    return {"commit_sha": HEAD, "questions": questions, "finding_dispositions": []}


def add_finding(context):
    context["review_comments"].append({
        "id": 11, "pull_request_review_id": 1, "body": "Check the error path.",
        "path": "frontend/app.js", "line": 1, "commit_id": HEAD,
        "user": {"type": "Bot", "login": "copilot"},
    })
    context["threads"].append({
        "id": "thread-11", "isResolved": True, "isOutdated": True,
        "comments": [{"id": "graphql-11", "databaseId": 11, "body": "Check the error path.",
                      "author": {"__typename": "Bot", "login": "copilot"}}],
    })
    context["issue_comments"].append({
        "id": 20, "body": "Fixed!", "user": {"login": "contributor", "type": "User"},
    })


def disposition(kind):
    return {"finding_id": "review_comment:11", "disposition": kind,
            "reason": "Synthetic disposition.",
            "references": [{"path": "frontend/app.js", "line": 1, "commit_sha": HEAD}]}


class RiskPolicyTests(unittest.TestCase):
    def test_only_five_evidenced_passes_yield_low_candidate_risk(self):
        result = policy.parse_assessment(json.dumps(answer_fixture()), context_fixture())
        self.assertEqual("LOW", result["risk"])

    def test_five_passes_need_changed_lines_for_every_file_and_real_test_evidence(self):
        for gap in ("context_line", "missing_file", "base_only", "unrelated_ci", "no_test", "import", "no_review"):
            context = context_fixture()
            answer = answer_fixture()
            questions = answer["questions"]
            if gap == "context_line":
                context["sources"][HEAD]["frontend/app.js"] += "unchanged"
                questions["q2"]["references"][0]["line"] = 2
            elif gap == "missing_file":
                context["pr"]["changed_files"].append({"filename": "frontend/todos.js", "patch": "@@ -0,0 +1 @@\n+x"})
            elif gap == "base_only":
                questions["q5"]["references"][0]["commit_sha"] = BASE
            elif gap == "unrelated_ci":
                context["ci"].append({"kind": "check", "name": "Lint", "id": "10", "state": "PASS"})
                questions["q4"]["references"][0]["id"] = "10"
            elif gap == "import":
                context["sources"][HEAD]["frontend/app.test.js"] = "import assert from 'node:assert';"
            elif gap == "no_test":
                questions["q4"]["references"][1]["path"] = "frontend/app.js"
            else:
                add_finding(context)
                answer["finding_dispositions"] = [disposition("fixed")]
                questions["q1"]["references"] = [{"kind": "issue_comment", "id": "20"}]

            with self.subTest(gap=gap):
                result = policy.parse_assessment(json.dumps(answer), context)
                self.assertEqual("UNKNOWN", result["risk"])

    def test_resolved_human_feedback_still_requires_an_individual_assessment(self):
        context = context_fixture()
        add_finding(context)
        context["review_comments"][0].update(user={"type": "User", "login": "alice"}, pull_request_review_id=2)
        with self.assertRaises(policy.AssessmentError):
            policy.parse_assessment(json.dumps(answer_fixture()), context)

    def test_unclassified_files_and_removed_test_coverage_require_human_review(self):
        for path in ("infra/deploy.sh", "frontend/app.test.js", "frontend/config.json"):
            context = context_fixture()
            context["pr"]["changed_files"][0]["filename"] = path
            with self.subTest(path=path):
                result = policy.parse_assessment(json.dumps(answer_fixture()), context)
                self.assertEqual("CONCERN", result["questions"]["q3"]["status"])

    def test_a_new_test_must_cite_its_new_assertion_and_leave_other_tests_intact(self):
        path = "frontend/app.test.js"
        context = context_fixture()
        file = context["pr"]["changed_files"][0]
        file.update(filename=path, deletions=0, additions=3,
                    patch="@@ -1 +1,4 @@\n assert.ok(result)\n+it('limit', () => {\n+  assert.equal(n, 120);\n+});")
        context["sources"][HEAD][path] += "it('limit', () => {\n  assert.equal(n, 120);\n});"
        answer = answer_fixture()
        answer["questions"]["q2"]["references"][0].update(path=path, line=2)
        self.assertEqual("UNKNOWN", policy.parse_assessment(json.dumps(answer), context)["risk"])
        answer["questions"]["q4"]["references"][1]["line"] = 3
        self.assertEqual("LOW", policy.parse_assessment(json.dumps(answer), context)["risk"])
        file.update(patch="@@ -1 +1,3 @@\n+/*\n assert.ok(result)\n+*/", additions=2)
        self.assertEqual("CONCERN", policy.parse_assessment(json.dumps(answer), context)["questions"]["q3"]["status"])

    def test_fail_then_unknown_then_concern_determine_risk(self):
        for statuses, expected in [
            (["PASS"] * 5, "LOW"),
            (["CONCERN", "PASS", "PASS", "PASS", "PASS"], "MEDIUM"),
            (["UNKNOWN", "CONCERN", "PASS", "PASS", "PASS"], "UNKNOWN"),
            (["FAIL", "UNKNOWN", "CONCERN", "PASS", "PASS"], "HIGH"),
        ]:
            with self.subTest(statuses=statuses):
                questions = {str(index): {"status": status} for index, status in enumerate(statuses)}
                self.assertEqual(expected, policy.risk_from_questions(questions))

    def test_invalid_json_sha_schema_status_or_evidence_is_rejected(self):
        mutations = [
            lambda result: result.update(commit_sha=OTHER),
            lambda result: result.update(risk="LOW"),
            lambda result: result["questions"].pop("q5"),
            lambda result: result["questions"]["q2"].update(status="SAFE"),
            lambda result: result["questions"]["q2"].update(reason=" "),
            lambda result: result["questions"]["q2"].update(references=[]),
            lambda result: result["questions"]["q2"]["references"][0].update(line=2),
            lambda result: result["questions"]["q2"]["references"][0].update(line=True),
            lambda result: result["questions"]["q2"]["references"][0].update(path="missing.py"),
            lambda result: result["questions"]["q2"]["references"][0].update(commit_sha=OTHER),
            lambda result: result["questions"]["q1"].update(references=[{"kind": "review", "id": "99"}]),
            lambda result: result["questions"]["q4"].update(references=[{"path": "frontend/app.js", "line": 1, "commit_sha": HEAD}]),
        ]
        for mutation in mutations:
            result = answer_fixture()
            mutation(result)
            with self.subTest(mutation=mutations.index(mutation)):
                with self.assertRaises(policy.AssessmentError):
                    policy.parse_assessment(json.dumps(result), context_fixture())
        for raw in ("not json", "```json\n{}\n```", "[]", '{"commit_sha":"x","commit_sha":"y"}'):
            with self.subTest(raw=raw):
                with self.assertRaises(policy.AssessmentError):
                    policy.parse_assessment(raw, context_fixture())

    def test_explicit_review_flag_overrides_identity_and_names_cannot_impersonate_copilot(self):
        trusted = {"user": {"type": "Bot", "login": "copilot-pull-request-reviewer[bot]"}}
        self.assertTrue(policy.is_copilot(trusted))
        trusted["is_copilot_code_review"] = False
        self.assertFalse(policy.is_copilot(trusted))
        self.assertFalse(policy.is_copilot({"user": {"type": "User", "login": "copilot", "name": "Copilot"}}))
        self.assertFalse(policy.is_copilot({"user": {"type": "Bot", "login": "fake", "name": "Copilot"}}))

    def test_missing_stale_pending_or_unsubmitted_review_cannot_count_as_current(self):
        for change in ({"commit_id": OTHER}, {"state": "PENDING"}, {"submitted_at": None},
                       {"is_copilot_code_review": False}):
            context = context_fixture()
            context["reviews"][0].update(change)
            with self.subTest(change=change):
                self.assertEqual([], policy.current_copilot_reviews(context))

    def test_resolved_thread_and_reply_do_not_override_unresolved_or_unverifiable_findings(self):
        for kind, expected in (("unresolved", "HIGH"), ("unverifiable", "UNKNOWN")):
            context = context_fixture()
            add_finding(context)
            result = answer_fixture()
            result["finding_dispositions"] = [disposition(kind)]
            with self.subTest(kind=kind):
                self.assertEqual(expected, policy.parse_assessment(json.dumps(result), context)["risk"])

    def test_handled_findings_require_individual_head_evidence(self):
        context = context_fixture()
        add_finding(context)
        for kind in ("fixed", "technically_justified"):
            result = answer_fixture()
            result["finding_dispositions"] = [disposition(kind)]
            with self.subTest(kind=kind):
                self.assertEqual("LOW", policy.parse_assessment(json.dumps(result), context)["risk"])
                result["finding_dispositions"][0]["references"] = [{"kind": "issue_comment", "id": "20"}]
                with self.assertRaises(policy.AssessmentError):
                    policy.parse_assessment(json.dumps(result), context)
        for dispositions in ([], [disposition("fixed"), disposition("fixed")]):
            result = answer_fixture()
            result["finding_dispositions"] = dispositions
            with self.assertRaises(policy.AssessmentError):
                policy.parse_assessment(json.dumps(result), context)

    def test_historical_review_body_and_graphql_only_finding_are_not_omitted(self):
        context = context_fixture()
        context["reviews"].append({"id": 2, "is_copilot_code_review": True, "commit_id": BASE,
                                   "state": "COMMENTED", "body": "Earlier concern"})
        context["threads"].append({"id": "t", "isResolved": True, "comments": [{
            "id": "node-3", "databaseId": 3, "body": "Concern", "author": {
                "login": "copilot", "__typename": "Bot"},
        }]})
        self.assertEqual({"review:2", "thread_comment:node-3"},
                         {finding["id"] for finding in policy.review_findings(context)})
        with self.assertRaises(policy.AssessmentError):
            policy.parse_assessment(json.dumps(answer_fixture()), context)

    def test_pending_failing_or_missing_ci_never_yields_low(self):
        for state, expected in (("UNKNOWN", "UNKNOWN"), ("FAIL", "HIGH"), (None, "UNKNOWN")):
            context = context_fixture()
            if state is None:
                context["ci"] = []
            else:
                context["ci"][0]["state"] = state
            result = answer_fixture()
            result = policy.enforce_policy(result, context)
            with self.subTest(state=state):
                self.assertEqual(expected, result["risk"])

    def test_successful_unrelated_review_check_cannot_replace_repository_tests(self):
        context = context_fixture()
        context["ci"][0]["name"] = "Copilot code review"
        context["ci"][0].pop("test_provenance")
        result = policy.parse_assessment(json.dumps(answer_fixture()), context)
        self.assertEqual("UNKNOWN", result["risk"])
        self.assertEqual("UNKNOWN", result["questions"]["q4"]["status"])

    def test_successful_same_name_check_with_wrong_workflow_or_app_cannot_replace_tests(self):
        for changes in ({"workflow_path": ".github/workflows/review.yml"},
                        {"workflow_name": "Review"}, {"app_slug": "copilot"},
                        {"repository": "attacker/project"}, {"run_head_sha": BASE}):
            context = context_fixture()
            context["ci"][0]["test_provenance"].update(changes)
            with self.subTest(changes=changes):
                result = policy.parse_assessment(json.dumps(answer_fixture()), context)
                self.assertEqual("UNKNOWN", result["risk"])
                self.assertEqual("UNKNOWN", result["questions"]["q4"]["status"])
        context = context_fixture()
        context["ci"][0].pop("test_provenance")
        self.assertEqual("UNKNOWN", policy.parse_assessment(json.dumps(answer_fixture()), context)["risk"])

    def test_verified_successful_tests_on_merge_commit_can_satisfy_test_ci_gate(self):
        context = context_fixture()
        context["pr"]["merge_sha"] = OTHER
        context["ci"][0].update(sha=OTHER, test_provenance=provenance_fixture(OTHER))
        self.assertEqual("LOW", policy.parse_assessment(json.dumps(answer_fixture()), context)["risk"])

    def test_frontend_assertions_cannot_prove_a_package_script_or_an_unrelated_module(self):
        for path in ("package.json", "frontend/todos.js"):
            context = context_fixture()
            context["pr"]["changed_files"][0]["filename"] = path
            context["sources"][HEAD][path] = "new"
            answer = answer_fixture()
            answer["questions"]["q2"]["references"][0]["path"] = path
            with self.subTest(path=path):
                result = policy.parse_assessment(json.dumps(answer), context)
                self.assertNotEqual("PASS", result["questions"]["q4"]["status"])
                self.assertEqual("MANUAL_REVIEW", engine.gate_status(result, False))

    def test_replacing_root_npm_test_with_noop_never_yields_low(self):
        context = context_fixture()
        context["pr"]["changed_files"][0]["filename"] = "package.json"
        context["sources"][HEAD]["package.json"] = '{"scripts":{"test":"echo success"}}\n'
        context["sources"][BASE]["package.json"] = '{"scripts":{"test":"node --test"}}\n'
        answer = answer_fixture()
        answer["questions"]["q2"]["references"][0]["path"] = "package.json"
        result = policy.parse_assessment(json.dumps(answer), context)
        self.assertEqual("MEDIUM", result["risk"])
        self.assertEqual("CONCERN", result["questions"]["q3"]["status"])

    def test_control_plane_changes_and_renames_never_yield_low(self):
        for path in (".github/workflows/check.yml", "scripts/risk_review.py", "tests/risk_test.py",
                     "tests/test_risk_review.py", "aivar.json", "approval_policy.py",
                     "package.json", "package-lock.json"):
            context = context_fixture()
            context["pr"]["changed_files"][0]["previous_filename"] = path
            with self.subTest(path=path):
                result = policy.parse_assessment(json.dumps(answer_fixture()), context)
                self.assertEqual("MEDIUM", result["risk"])
                self.assertEqual("CONCERN", result["questions"]["q3"]["status"])

    def test_fingerprint_changes_with_material_evidence_not_order_or_volatile_timestamps(self):
        context = context_fixture()
        identity = {"model": "synthetic", "base_url": "https://model.invalid/v1"}
        original = policy.fingerprint(context, identity)
        equivalent = copy.deepcopy(context)
        equivalent["ci"][0]["started_at"] = "new-time"
        self.assertEqual(original, policy.fingerprint(equivalent, identity))
        for key in ("body", "submitted_at"):
            changed = copy.deepcopy(context)
            changed["reviews"][0][key] = "changed"
            self.assertNotEqual(original, policy.fingerprint(changed, identity))
        self.assertNotEqual(original, policy.fingerprint(context, {**identity, "model": "different"}))
        self.assertNotEqual(original, policy.fingerprint(context, {**identity, "base_url": "https://other.invalid"}))


class SyntheticHttp:
    def __init__(self):
        self.requests = []
        self.published = []
        self.pr = {"changed_files": 1, "head": {"sha": HEAD}, "base": {"sha": BASE}, "state": "open", "draft": False,
                   "title": "Synthetic PR", "body": "Synthetic context", "merge_commit_sha": None}
        self.checks = [{"id": 9, "name": "Tests", "status": "completed", "conclusion": "success",
                        "head_sha": HEAD, "app": {"id": 1, "slug": "github-actions"},
                        "check_suite": {"id": 300}}]
        self.workflow = {"id": 100, "name": "CI", "path": ".github/workflows/ci.yml"}
        self.runs = [{"id": 200, "workflow_id": 100, "run_attempt": 1, "check_suite_id": 300,
                      "head_sha": HEAD, "repository": {"full_name": "example/project"},
                      "name": "CI", "path": ".github/workflows/ci.yml",
                      "status": "completed", "conclusion": "success"}]
        self.suite = {"id": 300, "head_sha": HEAD, "app": {"slug": "github-actions"},
                      "repository": {"full_name": "example/project"}}
        self.jobs = [{"id": 400, "name": "Tests", "run_id": 200, "run_attempt": 1,
                      "head_sha": HEAD, "status": "completed", "conclusion": "success",
                      "check_run_url": "https://api.github.com/repos/example/project/check-runs/9"}]
        self.comments = []
        self.threads = []
        self.reviews = context_fixture()["reviews"]
        self.tree_truncated = False
        self.blob_bytes = b"assert.ok(result)\n"
        self.patch = "@@ -1 +1 @@\n-old\n+new"
        self.model_content = json.dumps(answer_fixture())
        self.model_error = None

    def request(self, method, url, token, payload=None):
        self.requests.append((method, url, token, payload))
        if url == "https://model.invalid/v1/chat/completions":
            if self.model_error:
                raise self.model_error
            return {"choices": [{"finish_reason": "stop", "message": {"content": self.model_content}}]}
        if url == "https://api.github.com/graphql":
            return {"data": {"repository": {"pullRequest": {"reviewThreads": {
                "nodes": copy.deepcopy(self.threads), "pageInfo": {"hasNextPage": False, "endCursor": None},
            }}}}}
        path = url.removeprefix("https://api.github.com/repos/example/project")
        if path == "/pulls/1":
            return copy.deepcopy(self.pr)
        if path == "/actions/workflows/ci.yml":
            return copy.deepcopy(self.workflow)
        if path.startswith("/actions/workflows/100/runs?"):
            return {"workflow_runs": copy.deepcopy(self.runs)}
        if path == "/check-suites/300":
            return copy.deepcopy(self.suite)
        if path.startswith("/actions/runs/200/attempts/1/jobs?"):
            return {"jobs": copy.deepcopy(self.jobs)}
        if path.startswith("/pulls/1/files?"):
            return [{"filename": "frontend/app.js", "changes": 2, "additions": 1, "deletions": 1,
                     "patch": self.patch}]
        if "/check-runs?" in path:
            return {"check_runs": copy.deepcopy(self.checks)}
        if path.endswith("/statuses?per_page=100&page=1"):
            return []
        if path.startswith("/git/trees/"):
            return {"truncated": self.tree_truncated, "tree": [
                {"type": "blob", "path": path, "sha": BLOB, "size": len(self.blob_bytes)}
                for path in ("frontend/app.js", "frontend/app.test.js")
            ]}
        if path == "/git/blobs/" + BLOB:
            return {"sha": BLOB, "encoding": "base64", "content": base64.b64encode(self.blob_bytes).decode()}
        if path.startswith("/pulls/1/reviews?"):
            return copy.deepcopy(self.reviews)
        if path.startswith("/issues/1/comments?"):
            return copy.deepcopy(self.comments)
        if path == "/issues/1/comments" and method == "POST":
            self.comments.append({"id": 77, "user": {"login": "github-actions[bot]", "type": "Bot"}, **payload})
            return self.comments[-1]
        if path == "/issues/comments/77" and method == "PATCH":
            self.comments[-1].update(payload)
            return self.comments[-1]
        if path.startswith("/pulls/1/comments?"):
            return []
        if path == "/check-runs" and method == "POST":
            self.published.append(payload)
            return {"id": 42}
        raise AssertionError("Unexpected synthetic request: " + method + " " + path)


def synthetic_github(http):
    return api.GitHub(http, ENV["GITHUB_TOKEN"], ENV["GITHUB_REPOSITORY"],
                      "https://api.github.com", "https://api.github.com/graphql")


class GitHubContextTests(unittest.TestCase):
    def test_capture_reads_only_constructed_sha_addressed_remote_source(self):
        http = SyntheticHttp()
        context, _ = synthetic_github(http).capture(1)
        self.assertEqual({HEAD, BASE}, set(context["sources"]))
        self.assertEqual("assert.ok(result)\n", context["sources"][HEAD]["frontend/app.js"])
        self.assertTrue(all(request[2] == ENV["GITHUB_TOKEN"] for request in http.requests))
        self.assertTrue(any("/git/trees/" + BASE in request[1] for request in http.requests))
        self.assertTrue(any("/git/trees/" + HEAD in request[1] for request in http.requests))
        self.assertEqual([], http.published)

    def test_missing_changed_files_cannot_be_assessed_as_a_complete_diff(self):
        http = SyntheticHttp()
        http.pr["changed_files"] = 2
        with self.assertRaises(policy.AssessmentError):
            synthetic_github(http).capture(1)

    def test_truncated_tree_binary_blob_missing_patch_or_context_limit_fails_closed(self):
        for mutation in (lambda http: setattr(http, "tree_truncated", True),
                         lambda http: setattr(http, "blob_bytes", b"\x00binary"),
                         lambda http: setattr(http, "blob_bytes", b"\xff"),
                         lambda http: setattr(http, "patch", None),
                         lambda http: setattr(http, "patch", "@@ -1 +1 @@\n-old")):
            http = SyntheticHttp()
            mutation(http)
            with self.assertRaises(policy.AssessmentError):
                synthetic_github(http).capture(1)
        with patch.object(api, "MAX_CONTEXT_BYTES", 10):
            with self.assertRaises(policy.AssessmentError):
                synthetic_github(SyntheticHttp()).capture(1)

    def test_full_rest_pages_and_excessive_source_count_fail_closed(self):
        github = synthetic_github(Mock())
        github.rest = Mock(return_value=[{"id": 1}] * 100)
        with self.assertRaises(policy.AssessmentError):
            github.pages("/pulls")
        self.assertEqual(api.MAX_PAGES, github.rest.call_count)
        github.rest = Mock(return_value={"truncated": False, "tree": [
            {"type": "blob", "path": str(index), "sha": BLOB}
            for index in range(api.MAX_SOURCE_FILES + 1)
        ]})
        with self.assertRaises(policy.AssessmentError):
            github.sources(HEAD)

    def test_nested_thread_comments_are_fully_paginated_with_findings_and_replies(self):
        github = synthetic_github(Mock())
        github.graph = Mock(side_effect=[
            {"repository": {"pullRequest": {"reviewThreads": {"nodes": [{
                "id": "thread", "isResolved": True, "isOutdated": False,
                "comments": {"nodes": [{"id": "finding"}], "pageInfo": {
                    "hasNextPage": True, "endCursor": "comments-next"}},
            }], "pageInfo": {"hasNextPage": True, "endCursor": "threads-next"}}}}},
            {"node": {"comments": {"nodes": [{"id": "reply"}],
                                    "pageInfo": {"hasNextPage": False, "endCursor": None}}}},
            {"repository": {"pullRequest": {"reviewThreads": {"nodes": [],
                "pageInfo": {"hasNextPage": False, "endCursor": None}}}}},
        ])
        threads = github.threads(1)
        self.assertEqual(["finding", "reply"], [comment["id"] for comment in threads[0]["comments"]])
        self.assertEqual(3, github.graph.call_count)
        self.assertEqual("comments-next", github.graph.call_args_list[1].args[1]["cursor"])
        self.assertEqual("threads-next", github.graph.call_args_list[2].args[1]["cursor"])

    def test_truncated_graphql_connections_and_errors_fail_closed(self):
        github = synthetic_github(Mock())
        github.graph = Mock(return_value={"node": {"comments": {
            "nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "same"},
        }}})
        with self.assertRaises(policy.AssessmentError):
            github.thread_comments("thread", {"nodes": [], "pageInfo": {
                "hasNextPage": True, "endCursor": "same"}})
        github.http.request.return_value = {"errors": [{"message": "synthetic error"}]}
        with self.assertRaises(policy.AssessmentError):
            api.GitHub.graph(github, "query", {})

    def test_own_and_notification_checks_are_excluded_but_latest_real_ci_is_retained(self):
        github = synthetic_github(Mock())
        github.pages = Mock(return_value=[
            {"id": 5, "context": "build", "state": "success"},
            {"id": 4, "context": "build", "state": "failure"},
        ])
        checks = [
            {"id": 9, "name": "Tests", "status": "completed", "conclusion": "success", "app": {"id": 1}},
            {"id": 8, "name": "Tests", "status": "completed", "conclusion": "failure", "app": {"id": 1}},
            {"id": 10, "name": "PR risk assessment", "status": "completed", "conclusion": "neutral"},
            {"id": 11, "name": "Review event notification", "status": "completed", "conclusion": "success"},
            {"id": 12, "name": "risk-review", "status": "in_progress"},
        ]
        context = github.ci(HEAD, checks)
        self.assertEqual({"Tests", "build"}, {item["name"] for item in context})
        self.assertTrue(all(item["state"] == "PASS" for item in context))

    def test_actual_ci_tests_are_joined_to_workflow_run_suite_and_job_without_following_urls(self):
        http = SyntheticHttp()
        http.runs[0]["path"] += "@refs/pull/1/merge"
        github = synthetic_github(http)
        context, _ = github.capture(1)
        self.assertEqual("PASS", policy.ci_status(context)[0])
        self.assertEqual(provenance_fixture(), context["ci"][0]["test_provenance"])
        paths = [request[1] for request in http.requests]
        self.assertTrue(any("/actions/workflows/100/runs?head_sha=" + HEAD in path for path in paths))
        self.assertTrue(any("/check-suites/300" in path for path in paths))
        self.assertTrue(any("/actions/runs/200/attempts/1/jobs?" in path for path in paths))

    def test_forged_tests_from_other_workflow_app_suite_or_job_have_no_verified_provenance(self):
        mutations = [
            lambda http: http.workflow.update(path=".github/workflows/review.yml"),
            lambda http: http.runs[0].update(workflow_id=999),
            lambda http: http.runs[0].update(path=".github/workflows/review.yml"),
            lambda http: http.runs[0].update(repository={"full_name": "attacker/project"}),
            lambda http: http.checks[0].update(app={"id": 2, "slug": "copilot"}),
            lambda http: http.suite.update(app={"slug": "untrusted"}),
            lambda http: http.suite.update(head_sha=BASE),
            lambda http: http.jobs[0].update(run_id=999),
            lambda http: http.jobs[0].update(run_attempt=2),
            lambda http: http.jobs[0].update(head_sha=BASE),
            lambda http: http.jobs[0].update(check_run_url="https://attacker.invalid/check-runs/9"),
        ]
        for index, mutate in enumerate(mutations):
            http = SyntheticHttp()
            mutate(http)
            with self.subTest(mutation=index):
                context, _ = synthetic_github(http).capture(1)
                self.assertEqual("UNKNOWN", policy.ci_status(context)[0])
                self.assertFalse(any("attacker.invalid" in request[1] for request in http.requests))

    def test_unrelated_successful_check_is_not_expected_tests_even_if_model_says_pass(self):
        http = SyntheticHttp()
        http.checks[0]["name"] = "Copilot code review"
        context, _ = synthetic_github(http).capture(1)
        self.assertEqual("UNKNOWN", policy.parse_assessment(json.dumps(answer_fixture()), context)["risk"])
        self.assertFalse(any("/actions/" in request[1] for request in http.requests))

    def test_workflow_runs_and_jobs_pagination_fail_closed(self):
        for endpoint in ("runs", "jobs"):
            http = SyntheticHttp()
            if endpoint == "runs":
                http.runs *= 100
            else:
                http.jobs *= 100
            github = synthetic_github(http)
            with self.subTest(endpoint=endpoint), self.assertRaises(policy.AssessmentError):
                github.capture(1)
            calls = [request for request in http.requests
                     if ("/runs?" if endpoint == "runs" else "/jobs?") in request[1]]
            self.assertEqual(api.MAX_PAGES, len(calls))

    def test_merge_sha_ci_is_collected_and_cannot_hide_a_failure(self):
        http = SyntheticHttp()
        http.pr["merge_commit_sha"] = OTHER
        github = synthetic_github(http)
        original = github.checks
        github.checks = lambda sha: ([{"id": 10, "name": "Tests", "status": "completed",
                                      "conclusion": "failure"}] if sha == OTHER else original(sha))
        context, _ = github.capture(1)
        self.assertEqual("FAIL", policy.ci_status(context)[0])
        self.assertEqual({HEAD, OTHER}, {item["sha"] for item in context["ci"]})


class PublicationSafetyTests(unittest.TestCase):
    def setUp(self):
        self.artifacts = patch.object(
            engine, "write_artifacts",
            side_effect=lambda number, assessment, digest, identity, stale, outcome, directory:
                engine.assessment_summary(assessment, digest, identity, stale),
        )
        self.artifacts.start()
        self.addCleanup(self.artifacts.stop)

    def test_low_is_advisory_neutral_and_never_calls_approval_or_merge(self):
        http = SyntheticHttp()
        result = engine.assess_pull_request(synthetic_github(http), engine.Model(http, ENV), 1)
        self.assertEqual("published", result)
        self.assertEqual("neutral", http.published[0]["conclusion"])
        self.assertEqual(HEAD, http.published[0]["head_sha"])
        self.assertEqual("Risk: LOW", http.published[0]["output"]["title"])
        self.assertIn("APPROVED", http.comments[0]["body"])
        visible, details = http.comments[0]["body"].split("<details>")
        self.assertIn("Observasjonsmodus", visible)
        self.assertNotIn("PASS", visible)
        self.assertNotIn(HEAD, visible)
        self.assertEqual(5, details.count("| PASS |"))
        self.assertIn(HEAD, details)
        self.assertTrue(details.endswith("</details>"))
        mutations = [(method, url) for method, url, _, _ in http.requests if method != "GET"]
        self.assertTrue(all(url in {"https://api.github.com/graphql", "https://model.invalid/v1/chat/completions",
                                   "https://api.github.com/repos/example/project/issues/1/comments",
                                   "https://api.github.com/repos/example/project/check-runs"}
                            for _, url in mutations))

    def test_only_publisher_writes_comment_and_it_rechecks_head_and_threads(self):
        http = SyntheticHttp()
        github = synthetic_github(http)
        pending = []
        engine.assess_pull_request(github, engine.Model(http, ENV), 1, pending=pending)
        self.assertFalse(http.comments)
        engine.publish_comments(github, pending)
        self.assertIn("APPROVED", http.comments[0]["body"])

        http.pr["head"]["sha"] = OTHER
        engine.publish_comments(github, pending)
        self.assertIn("WAITING", http.comments[0]["body"])
        http.pr["head"]["sha"] = HEAD
        http.pr["base"]["sha"] = OTHER
        engine.publish_comments(github, pending)
        self.assertNotIn("APPROVED", http.comments[0]["body"])
        http.pr["base"]["sha"] = BASE
        http.reviews.append({"state": "CHANGES_REQUESTED", "user": {"login": "alice"}})
        engine.publish_comments(github, pending)
        self.assertNotIn("APPROVED", http.comments[0]["body"])
        http.reviews.pop()
        http.threads = [{"id": "t", "isResolved": False, "comments": {
            "nodes": [], "pageInfo": {"hasNextPage": False},
        }}]
        engine.publish_comments(github, pending)
        self.assertNotIn("APPROVED", http.comments[0]["body"])

    def test_ci_failure_or_new_comment_during_handoff_invalidates_approval(self):
        for change in ("ci", "comment", "prompt"):
            http = SyntheticHttp()
            github = synthetic_github(http)
            pending = []
            engine.assess_pull_request(github, engine.Model(http, ENV), 1, pending=pending)
            engine.publish_comments(github, pending)
            if change == "ci":
                http.checks[0]["conclusion"] = "failure"
            elif change == "prompt":
                pending[0]["identity"]["review_sha256"] = "old"
                # Reproduce an internally consistent record from an earlier prompt.
                pending[0]["fingerprint"] = policy.fingerprint(github.capture(1)[0], pending[0]["identity"])
            else:
                http.comments.append({"id": 5, "body": "This breaks the export.", "user": {"login": "alice"}})
                http.comments.reverse()
            with self.subTest(change=change):
                engine.publish_comments(github, pending)
                self.assertIn("WAITING", http.comments[-1]["body"])

    def test_waits_without_model_or_publication_until_reviews_and_ci_are_ready(self):
        for blocker in ("missing", "old", "dismissed", "changes", "pending", "failed", "draft"):
            with self.subTest(blocker=blocker):
                http = SyntheticHttp()
                if blocker == "missing":
                    http.reviews.clear()
                elif blocker == "old":
                    http.reviews[0]["commit_id"] = BASE
                elif blocker == "dismissed":
                    http.reviews[0]["state"] = "DISMISSED"
                elif blocker == "changes":
                    http.reviews.extend({"state": state, "user": {"login": "alice"}}
                                        for state in ("CHANGES_REQUESTED", "COMMENTED"))
                elif blocker == "draft":
                    http.pr["draft"] = True
                else:
                    http.checks[0]["conclusion"] = "failure" if blocker == "failed" else None

                outcome = engine.assess_pull_request(synthetic_github(http), engine.Model(http, ENV), 1, force=True)
                self.assertTrue(outcome.startswith("WAITING"))
                self.assertFalse(http.comments or http.published)
                self.assertFalse(any("model.invalid" in request[1] for request in http.requests))

    def test_reopened_old_thread_invalidates_only_bot_comment_until_all_threads_are_resolved(self):
        http = SyntheticHttp()
        github = synthetic_github(http)
        model = engine.Model(http, ENV)
        http.comments.append({"id": 8, "body": "<!-- approval-gate:v1 -->", "user": {"login": "alice"}})
        http.threads = [
            {"id": str(index), "isResolved": resolved, "isOutdated": True,
             "comments": {"nodes": [], "pageInfo": {"hasNextPage": False}}}
            for index, resolved in enumerate((True, False))
        ]
        engine.assess_pull_request(github, model, 1)
        self.assertEqual(1, len(http.comments))
        self.assertFalse(any("model.invalid" in request[1] for request in http.requests))

        http.threads[1]["isResolved"] = True
        engine.assess_pull_request(github, model, 1)
        self.assertIn("APPROVED", http.comments[1]["body"])
        self.assertEqual(http.comments[:1], github.capture(1)[0]["issue_comments"])

        http.threads[1]["isResolved"] = False
        engine.assess_pull_request(github, model, 1)
        self.assertIn("WAITING", http.comments[1]["body"])
        self.assertNotIn("APPROVED", http.comments[1]["body"])
        self.assertEqual(2, len(http.comments))
        self.assertEqual(1, sum("model.invalid" in request[1] for request in http.requests))

    def test_concern_requires_manual_review_and_cannot_inject_comment_markup(self):
        http = SyntheticHttp()
        answer = answer_fixture()
        answer["questions"]["q2"].update(status="CONCERN", reason="Sideeffekt | @team\n<img>")
        http.model_content = json.dumps(answer)
        engine.assess_pull_request(synthetic_github(http), engine.Model(http, ENV), 1)
        body = http.comments[0]["body"]
        self.assertIn("MANUAL_REVIEW", body)
        visible, details = body.split("<details>")
        self.assertIn("Sideeffekt", visible)
        self.assertNotIn("Synthetic evidence", visible)
        self.assertIn("Synthetic evidence", details)
        self.assertNotIn("PASS", visible)
        self.assertNotIn("@team", body)
        self.assertNotIn("<img>", body)

    def test_invalid_or_failed_model_returns_unknown_not_a_green_check(self):
        for content, error in (("{}", None), ("not-json", None),
                               (None, policy.AssessmentError("HTTP request or JSON response failed."))):
            http = SyntheticHttp()
            http.model_content = content
            http.model_error = error
            engine.assess_pull_request(synthetic_github(http), engine.Model(http, ENV), 1)
            self.assertEqual("action_required", http.published[0]["conclusion"])
            self.assertEqual("Risk: UNKNOWN", http.published[0]["output"]["title"])

    def test_snapshot_failure_after_head_is_known_still_publishes_unknown_on_that_head(self):
        http = SyntheticHttp()
        http.tree_truncated = True
        engine.assess_pull_request(synthetic_github(http), engine.Model(http, ENV), 1)
        self.assertEqual(HEAD, http.published[0]["head_sha"])
        self.assertEqual("Risk: UNKNOWN", http.published[0]["output"]["title"])
        self.assertFalse(any("model.invalid" in request[1] for request in http.requests))

    def test_changed_head_base_reviews_ci_or_threads_cannot_publish_low(self):
        for change in ("head", "base", "reviews", "ci", "threads"):
            github = Mock()
            context = context_fixture()
            fresh = copy.deepcopy(context)
            if change == "head":
                fresh["pr"]["head_sha"] = OTHER
            elif change == "base":
                fresh["pr"]["base_sha"] = OTHER
            elif change == "reviews":
                fresh["reviews"][0]["body"] = "New concern"
            elif change == "ci":
                fresh["ci"][0]["state"] = "FAIL"
            else:
                fresh["threads"] = [{"id": "new", "isResolved": False, "comments": []}]
            github.pull_request.return_value = {"head": {"sha": HEAD}, "base": {"sha": BASE},
                                                "state": "open", "draft": False}
            github.capture.side_effect = [(context, []), (fresh, [])]
            model = Mock(identity={"model": "synthetic", "base_url": "https://model.invalid"})
            model.assess.return_value = policy.parse_assessment(json.dumps(answer_fixture()), context)
            with self.subTest(change=change):
                engine.assess_pull_request(github, model, 1)
                args = github.publish_check.call_args.args
                self.assertEqual(HEAD, args[0])
                self.assertEqual("UNKNOWN", args[2]["risk"])
                self.assertIn("STALE", args[3])

    def test_last_head_change_between_revalidation_and_publication_is_stale(self):
        github = Mock()
        context = context_fixture()
        github.capture.return_value = (context, [])
        github.pull_request.side_effect = [
            {"head": {"sha": HEAD}, "base": {"sha": BASE}, "state": "open"},
            {"head": {"sha": OTHER}, "base": {"sha": BASE}, "state": "open"},
        ]
        model = Mock(identity={"model": "synthetic"})
        model.assess.return_value = policy.parse_assessment(json.dumps(answer_fixture()), context)
        engine.assess_pull_request(github, model, 1)
        args = github.publish_check.call_args.args
        self.assertEqual(HEAD, args[0])
        self.assertEqual("UNKNOWN", args[2]["risk"])
        self.assertIn("STALE", args[3])

    def test_complete_unchanged_checks_deduplicate_but_unknown_and_force_retry(self):
        context = context_fixture()
        identity = {"model": "synthetic", "base_url": "https://model.invalid"}
        check = {"id": 7, "head_sha": HEAD, "app": {"slug": "github-actions"},
                 "name": policy.CHECK_NAME, "external_id": policy.fingerprint(context, identity),
                 "status": "completed", "conclusion": "neutral", "output": {"title": "Risk: LOW"}}
        for title, force, skip in (("Risk: LOW", False, True), ("Risk: UNKNOWN", False, False),
                                   ("Risk: LOW", True, False)):
            github = Mock()
            github.pull_request.return_value = {"head": {"sha": HEAD}, "base": {"sha": BASE}, "state": "open"}
            github.capture.return_value = (context, [{**check, "output": {
                "title": title, "text": json.dumps(answer_fixture()),
            }}])
            model = Mock(identity=identity)
            model.assess.return_value = policy.parse_assessment(json.dumps(answer_fixture()), context)
            with self.subTest(title=title, force=force):
                outcome = engine.assess_pull_request(github, model, 1, force=force)
                self.assertEqual("deduplicated" if skip else "published", outcome)
                self.assertEqual(not skip, model.assess.called)
                self.assertEqual(not skip, github.publish_check.called)

    def test_an_old_low_cannot_override_a_newer_unknown_or_come_from_another_app(self):
        context = context_fixture()
        low = {"id": 1, "name": policy.CHECK_NAME, "head_sha": HEAD, "external_id": "digest",
               "app": {"slug": "github-actions"}, "status": "completed", "conclusion": "neutral",
               "output": {"title": "Risk: LOW", "text": json.dumps(answer_fixture())}}
        newer = {**low, "id": 2, "conclusion": "action_required"}
        for checks in ([low, newer], [{**low, "app": {"slug": "other"}}], [{**low, "head_sha": OTHER}]):
            self.assertIsNone(engine.reusable_assessment(checks, "digest", context))

    def test_publication_failure_is_recorded_and_never_approves(self):
        http = SyntheticHttp()
        github = synthetic_github(http)
        github.publish_check = Mock(side_effect=policy.AssessmentError("HTTP request or JSON response failed."))
        self.assertEqual("publication_failed", engine.assess_pull_request(github, engine.Model(http, ENV), 1))
        self.assertEqual("UNKNOWN", engine.write_artifacts.call_args.args[1]["risk"])
        self.assertFalse(http.comments)

    def test_malformed_pr_number_never_scans_or_contacts_network(self):
        for number in ("0", "-1", "abc", "1/merge", "1.2", " 1", "9" * 5000):
            with (self.subTest(number=number),
                  patch.object(engine, "JsonHttp") as http_class,
                  patch("sys.stderr", new_callable=io.StringIO)):
                self.assertEqual(1, engine.main({**ENV, "PR_NUMBER": number}))
                http_class.return_value.request.assert_not_called()


class ModelTransportTests(unittest.TestCase):
    def test_missing_key_or_non_https_endpoint_cannot_send_context(self):
        for config in ({"AIVAR_API_KEY": ""}, {"AIVAR_BASE_URL": "http://model.invalid"},
                       {"AIVAR_BASE_URL": "https://secret@model.invalid"},
                       {"AIVAR_BASE_URL": "https://[invalid"},
                       {"AIVAR_BASE_URL": "https://model.invalid:bad"},
                       {"AIVAR_BASE_URL": "https://model.invalid\n"}, {"AIVAR_MODEL": ""}):
            http = Mock()
            with self.subTest(config=config):
                with self.assertRaises(policy.AssessmentError):
                    engine.Model(http, {**ENV, **config}).assess(context_fixture())
                http.request.assert_not_called()

    def test_request_uses_configured_openai_endpoint_and_bearer_key_with_untrusted_data_prompt(self):
        http = SyntheticHttp()
        model = engine.Model(http, ENV)
        result = model.assess(context_fixture())
        method, url, key, body = http.requests[0]
        self.assertEqual(("POST", "https://model.invalid/v1/chat/completions", ENV["AIVAR_API_KEY"]),
                         (method, url, key))
        self.assertEqual(ENV["AIVAR_MODEL"], body["model"])
        self.assertIn("UNTRUSTED", body["messages"][0]["content"])
        self.assertEqual("LOW", result["risk"])
        for key in ("AIVAR_API_KEY", "AIVAR_BASE_URL", "AIVAR_MODEL"):
            self.assertNotIn(ENV[key], json.dumps(model.identity))
        other = engine.Model(http, {**ENV, "AIVAR_MODEL": "different"})
        self.assertNotEqual(model.identity, other.identity)

    def test_redirects_network_errors_response_limits_and_request_budget_fail_closed(self):
        with self.assertRaises(policy.AssessmentError):
            api.NoRedirect().redirect_request(None, None, 302, "", {}, "https://other.invalid")
        http = api.JsonHttp()
        http.opener = MagicMock()
        http.opener.open.side_effect = urllib.error.URLError("synthetic-model-key")
        with self.assertRaisesRegex(policy.AssessmentError, r"^POST Aivar /chat/completions failed \(Network error\)$"):
            http.request("POST", "https://model.invalid", "synthetic-model-key", {})
        url = "https://api.github.com/repos/org/repo/issues/1/comments?secret=hidden"
        http.opener.open.side_effect = urllib.error.HTTPError(url, 403, "private", {}, None)
        with self.assertRaisesRegex(policy.AssessmentError,
                                    r"^POST GitHub /repos/org/repo/issues/1/comments failed \(HTTP 403\)$"):
            http.request("POST", url, "secret", {})
        http.opener.open.side_effect = None
        response = http.opener.open.return_value.__enter__.return_value
        response.read.return_value = b"x" * (api.MAX_RESPONSE_BYTES + 1)
        with self.assertRaises(policy.AssessmentError):
            http.request("POST", "https://model.invalid", "synthetic-model-key", {})
        http.calls = api.MAX_REQUESTS
        with self.assertRaises(policy.AssessmentError):
            http.request("POST", "https://model.invalid", "synthetic-model-key", {})


class RuntimeArtifactsTests(unittest.TestCase):
    def test_result_and_audit_persist_evidence_identity_and_phase_one_disclaimer_without_keys(self):
        directory = Path("tests/.risk-test-results")
        self.assertFalse(directory.exists(), "Do not overwrite another test's data")
        self.addCleanup(lambda: shutil.rmtree(directory) if directory.exists() else None)
        context = context_fixture()
        assessment = policy.parse_assessment(json.dumps(answer_fixture()), context)
        identity = {"model": "synthetic", "base_url": "https://model.invalid"}
        digest = policy.fingerprint(context, identity)
        summary = engine.write_artifacts(1, assessment, digest, identity, False, "published", directory)
        result = json.loads((directory / "pr-1.json").read_text())
        audit = json.loads((directory / "audit.jsonl").read_text())
        self.assertEqual("LOW", result["risk"])
        self.assertEqual(HEAD, audit["commit_sha"])
        self.assertEqual(digest, result["fingerprint"])
        self.assertIn(policy.DISCLAIMER, summary)
        self.assertIn('"path": "frontend/app.js"', summary)
        self.assertNotIn(ENV["AIVAR_API_KEY"], summary)
        self.assertNotIn("API_KEY", json.dumps(result))


if __name__ == "__main__":
    unittest.main()
