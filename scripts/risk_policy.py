"""Pure, fail-closed phase-one assessment policy. No GitHub mutations live here."""

import hashlib
import json
import re

ENGINE_VERSION = "phase1-5"
EXPECTED_CI_WORKFLOW = ".github/workflows/ci.yml"
EXPECTED_CI_NAME = "CI"
EXPECTED_TEST_JOB = "Tests"
CHECK_NAME = "PR risk assessment"
DISCLAIMER = "Candidate only; human approval required in phase 1"
STATUSES = {"PASS", "CONCERN", "FAIL", "UNKNOWN"}
COPILOT_LOGINS = {"copilot-pull-request-reviewer[bot]", "copilot"}
NOTIFICATION_CHECKS = {
    CHECK_NAME.lower(), "risk-review", "assess-risk", "risk event notification",
    "review event notification", "risk review events", "publish gate comment",
}
SHA_PATTERN = re.compile(r"[0-9a-f]{40}")


class AssessmentError(Exception):
    """An intentionally content-free error safe to print or put in a Check."""


def is_copilot(review):
    if "is_copilot_code_review" in review:
        return review["is_copilot_code_review"] is True

    return is_copilot_author(review.get("user", {}))


def is_copilot_author(author):
    return (
        author.get("type") == "Bot"
        and author.get("login", "").lower() in COPILOT_LOGINS
    )


def current_copilot_reviews(context):
    return [
        review for review in context["reviews"]
        if is_copilot(review)
        and review.get("commit_id") == context["pr"]["head_sha"]
        and review.get("state") in {"COMMENTED", "APPROVED", "CHANGES_REQUESTED"}
        and review.get("submitted_at")
    ]


class Waiting(Exception):
    """The PR is not ready for assessment yet."""


def require_reviews(context):
    if not current_copilot_reviews(context):
        raise Waiting("Venter på Copilot-review av siste commit.")

    if any(thread.get("isResolved") is not True for thread in context["threads"]):
        raise Waiting("Alle reviewtråder må være løst, også eldre tråder.")

    # GitHub returns reviews chronologically. Comments do not lift a change request.
    blocking = set()
    for review in context["reviews"]:
        author = (review.get("user") or {}).get("login")
        if review["state"] == "CHANGES_REQUESTED":
            blocking.add(author)
        elif author and review["state"] == "APPROVED":
            blocking.discard(author)

    if blocking:
        raise Waiting("Det finnes aktive krav om endringer.")


def review_findings(context):
    # Review summaries can contain concerns even without inline comments.
    findings = []
    rest_ids = {str(comment["id"]) for comment in context["review_comments"]}
    for kind, items in (("review", context["reviews"]), ("review_comment", context["review_comments"])):
        for item in items:
            if (item.get("body") or "").strip():
                findings.append({"id": f"{kind}:{item['id']}", "kind": kind, "data": item})

    for thread in context["threads"]:
        for comment in thread["comments"]:
            if str(comment.get("databaseId")) not in rest_ids and (comment.get("body") or "").strip():
                findings.append({
                    "id": "thread_comment:" + str(comment["id"]),
                    "kind": "thread_comment", "data": comment,
                })

    return findings


# This repository has no browser tests for HTML or CSS.
MODULE_TESTS = {
    "frontend/app.js": "frontend/app.test.js",
    "frontend/todos.js": "frontend/todos.test.js",
}


def is_frontend_test(path):
    return bool(re.fullmatch(r"frontend/[a-zA-Z0-9_-]+\.test\.js", path))


def requires_manual_review(file):
    # Only the known example app and additive tests are within this pilot.
    path = file["filename"]
    if file.get("previous_filename") or file.get("status") in {"renamed", "removed"}:
        return True
    if is_frontend_test(path):
        # Limit test edits to a single contiguous addition of a standalone test.
        rows = file.get("patch", "").split("\n")
        inserted = [i for i, row in enumerate(rows) if row.startswith("+")]
        if file.get("deletions") != 0 or not inserted:
            return True

        block = "\n".join(rows[i][1:] for i in inserted).strip()
        return not (
            inserted[-1] - inserted[0] + 1 == len(inserted)
            and block.startswith("it(") and block.endswith("});")
            and "/*" not in block and "*/" not in block
        )
    return path not in MODULE_TESTS


def added_lines(file):
    """Return the nonblank HEAD lines introduced by a unified diff."""
    line = None
    added = []
    for row in file.get("patch", "").split("\n"):
        if row.startswith("@@"):
            match = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", row)
            if not match:
                return []
            line = int(match[1])
        elif line is not None and row.startswith(("+", " ")):
            if row.startswith("+") and row[1:].strip():
                added.append(line)
            line += 1

    return added


def test_assertions(context):
    """Candidate assertion lines in files matched by the repository's npm test command."""
    sources = context["sources"][context["pr"]["head_sha"]]
    return {
        path: [number for number, line in enumerate(source.splitlines(), 1)
               if re.match(r"^\s*assert(?:\.\w+)?\s*\(", line)]
        for path, source in sources.items() if is_frontend_test(path)
    }


def ci_status(context):
    checks = context["ci"]
    if not checks:
        return "UNKNOWN", "No independent CI evidence is available."

    if any(item["state"] == "FAIL" for item in checks):
        return "FAIL", "An independent CI check or status failed."

    if any(item["state"] != "PASS" for item in checks):
        return "UNKNOWN", "Independent CI is pending or has no successful result."

    if not any(is_expected_test_ci(item, context) for item in checks):
        return "UNKNOWN", "No successful Tests job has verified GitHub Actions CI workflow provenance."

    return "PASS", "Verified repository CI Tests and independent CI completed successfully."


def is_expected_test_ci(item, context):
    provenance = item.get("test_provenance") or {}
    sha = item.get("sha")
    return (
        item.get("kind") == "check" and item.get("name") == EXPECTED_TEST_JOB
        and item.get("state") == "PASS"
        and sha in {context["pr"]["head_sha"], context["pr"].get("merge_sha")}
        and provenance.get("repository") == context.get("repository")
        and bool(context.get("repository"))
        and provenance.get("workflow_path") == EXPECTED_CI_WORKFLOW
        and provenance.get("workflow_name") == EXPECTED_CI_NAME
        and provenance.get("app_slug") == "github-actions"
        and provenance.get("check_run_id") == str(item.get("id"))
        and provenance.get("run_head_sha") == sha
        and provenance.get("suite_head_sha") == sha
        and provenance.get("job_head_sha") == sha
        and provenance.get("run_status") == "completed"
        and provenance.get("run_conclusion") == "success"
        and provenance.get("job_status") == "completed"
        and provenance.get("job_conclusion") == "success"
    )


def risk_from_questions(questions):
    statuses = {question["status"] for question in questions.values()}
    if "FAIL" in statuses:
        return "HIGH"
    if "UNKNOWN" in statuses:
        return "UNKNOWN"
    if "CONCERN" in statuses:
        return "MEDIUM"

    return "LOW"


def unknown_assessment(head_sha, reason):
    questions = {
        "q" + str(index): {"status": "UNKNOWN", "reason": reason, "references": []}
        for index in range(1, 6)
    }
    return {
        "commit_sha": head_sha, "questions": questions,
        "finding_dispositions": [], "risk": "UNKNOWN",
    }


def reference_catalog(context):
    catalog = set()
    for key, kind in (("reviews", "review"), ("review_comments", "review_comment"),
                      ("issue_comments", "issue_comment")):
        for item in context[key]:
            catalog.add((kind, str(item["id"])))

    for thread in context["threads"]:
        catalog.add(("thread", str(thread["id"])))
        for comment in thread["comments"]:
            catalog.add(("thread_comment", str(comment["id"])))

    for item in context["ci"]:
        catalog.add((item["kind"], str(item["id"])))

    return catalog


def validate_reference(reference, context, catalog):
    if not isinstance(reference, dict):
        raise AssessmentError("Invalid evidence reference.")

    if set(reference) == {"path", "line", "commit_sha"}:
        sha = reference["commit_sha"]
        path = reference["path"]
        line = reference["line"]
        source = context["sources"].get(sha, {}).get(path)
        if (
            source is None or type(line) is not int
            or not 1 <= line <= len(source.splitlines())
        ):
            raise AssessmentError("Evidence does not identify captured source lines.")
        return

    if set(reference) == {"kind", "id"}:
        if (reference["kind"], str(reference["id"])) in catalog:
            return

    raise AssessmentError("Evidence does not identify captured context.")


def validate_references(references, context, catalog):
    if not isinstance(references, list) or not references:
        raise AssessmentError("Assessment is missing evidence.")

    for reference in references:
        validate_reference(reference, context, catalog)


def unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise AssessmentError("Duplicate JSON keys are not permitted.")
        result[key] = value

    return result


def parse_assessment(raw, context):
    try:
        result = json.loads(raw, object_pairs_hook=unique_json_object)
        if not isinstance(result, dict) or set(result) != {
            "commit_sha", "questions", "finding_dispositions",
        }:
            raise AssessmentError("Invalid assessment schema.")
        if result["commit_sha"] != context["pr"]["head_sha"]:
            raise AssessmentError("Assessment SHA does not match the captured head.")
        questions = result["questions"]
        if not isinstance(questions, dict) or set(questions) != {"q1", "q2", "q3", "q4", "q5"}:
            raise AssessmentError("Assessment must contain exactly Q1 through Q5.")
        catalog = reference_catalog(context)

        for question in questions.values():
            if not isinstance(question, dict) or set(question) != {"status", "reason", "references"}:
                raise AssessmentError("Invalid question schema.")
            if question["status"] not in STATUSES:
                raise AssessmentError("Invalid question status.")
            if (not isinstance(question["reason"], str) or not question["reason"].strip()
                    or len(question["reason"]) > 2000):
                raise AssessmentError("Assessment is missing a reason.")
            validate_references(question["references"], context, catalog)

        dispositions = result["finding_dispositions"]
        if not isinstance(dispositions, list):
            raise AssessmentError("Invalid finding dispositions.")
        expected_ids = {finding["id"] for finding in review_findings(context)}
        actual_ids = []

        for disposition in dispositions:
            if not isinstance(disposition, dict) or set(disposition) != {
                "finding_id", "disposition", "reason", "references",
            }:
                raise AssessmentError("Invalid finding disposition schema.")
            actual_ids.append(disposition["finding_id"])
            if disposition["disposition"] not in {
                "fixed", "technically_justified", "unresolved", "unverifiable",
            }:
                raise AssessmentError("Invalid finding disposition.")
            if (not isinstance(disposition["reason"], str) or not disposition["reason"].strip()
                    or len(disposition["reason"]) > 2000):
                raise AssessmentError("Finding disposition is missing a reason.")
            validate_references(disposition["references"], context, catalog)
            if disposition["disposition"] in {"fixed", "technically_justified"}:
                if not any(
                    reference.get("commit_sha") == context["pr"]["head_sha"]
                    for reference in disposition["references"]
                ):
                    raise AssessmentError("Handled finding requires head source evidence.")

        if len(actual_ids) != len(set(actual_ids)) or set(actual_ids) != expected_ids:
            raise AssessmentError("Every review item must be dispositioned exactly once.")

        for name in ("q2", "q3", "q5"):
            if context["pr"]["changed_files"] and not any(
                "path" in reference for reference in questions[name]["references"]
            ):
                raise AssessmentError("Code analysis requires captured source evidence.")
        if not any(reference.get("kind") in {"check", "status"}
                   for reference in questions["q4"]["references"]):
            raise AssessmentError("Q4 requires independent CI evidence.")

    except (ValueError, TypeError, KeyError, AttributeError):
        raise AssessmentError("Invalid structured model response.") from None

    return enforce_policy(result, context)


def enforce_policy(result, context):
    questions = result["questions"]
    if not current_copilot_reviews(context):
        questions["q1"] = {
            "status": "UNKNOWN", "reason": "No submitted Copilot review matches the head SHA.",
            "references": [],
        }

    for disposition in result["finding_dispositions"]:
        if disposition["disposition"] in {"unresolved", "unverifiable"}:
            status = "FAIL" if disposition["disposition"] == "unresolved" else "UNKNOWN"
            if questions["q1"]["status"] != "FAIL":
                questions["q1"] = {
                    "status": status, "reason": "A review item is " + disposition["disposition"] + ".",
                    "references": disposition["references"],
                }

    files = context["pr"]["changed_files"]
    if (not files or any(requires_manual_review(file) for file in files)) and questions["q3"]["status"] == "PASS":
        questions["q3"]["status"] = "CONCERN"
        questions["q3"]["reason"] = "Endringen går utenfor det avgrensede området for automatisk godkjenning."

    status, reason = ci_status(context)
    if status != "PASS" and questions["q4"]["status"] != "FAIL":
        questions["q4"]["status"] = status
        questions["q4"]["reason"] = reason

    verify_pass_evidence(questions, context)

    result["risk"] = risk_from_questions(questions)
    return result


def verify_pass_evidence(questions, context):
    head = context["pr"]["head_sha"]

    def citations(key, kind):
        return {str(ref["id"]) for ref in questions[key]["references"] if ref.get("kind") == kind}

    def head_lines(key):
        return {(ref["path"], ref["line"]) for ref in questions[key]["references"]
                if ref.get("commit_sha") == head}

    def missing(key, reason):
        if questions[key]["status"] == "PASS":
            questions[key].update(status="UNKNOWN", reason=reason)

    current_ids = {str(review["id"]) for review in current_copilot_reviews(context)}
    if not current_ids.intersection(citations("q1", "review")):
        missing("q1", "Mangler henvisning til Copilot-review av siste commit.")

    files = context["pr"]["changed_files"]
    cited = head_lines("q2")
    for file in files:
        changes = {(file["filename"], line) for line in added_lines(file)}
        if not changes.intersection(cited):
            missing("q2", "Mangler henvisning til en endret linje i " + file["filename"])
            break

    for key in ("q3", "q5"):
        if not head_lines(key):
            missing(key, "Mangler kodehenvisning til siste commit.")

    if questions["q4"]["status"] != "PASS":
        return

    tests = {str(item["id"]) for item in context["ci"] if is_expected_test_ci(item, context)}
    if not tests.intersection(citations("q4", "check")):
        missing("q4", "Mangler henvisning til den verifiserte Tests-jobben.")
        return

    assertions = test_assertions(context)
    cited = head_lines("q4")
    for file in files:
        path = file["filename"]
        if is_frontend_test(path):
            test = path
            lines = set(assertions.get(test, [])).intersection(added_lines(file))
        elif path in MODULE_TESTS:
            test = MODULE_TESTS[path]
            lines = assertions.get(test, [])
        else:
            questions["q4"].update(
                status="CONCERN",
                reason=f"Grønn CI dokumenterer ikke at endringen i {path} er testet. Kontroller den separat.",
            )
            return

        if cited.isdisjoint((test, line) for line in lines):
            missing("q4", "Mangler henvisning til en relevant kontroll i " + test)
            return


def fingerprint(context, model_identity):
    def stable(value):
        if isinstance(value, dict):
            return {
                key: stable(item) for key, item in value.items()
                if key not in {"started_at", "completed_at"}
            }
        if isinstance(value, list):
            items = [stable(item) for item in value]
            return sorted(items, key=lambda item: json.dumps(item, sort_keys=True))
        return value

    payload = {"context": stable(context), "model": model_identity, "engine": ENGINE_VERSION}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
