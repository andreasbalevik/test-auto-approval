#!/usr/bin/env python3
"""Assess PR risk from the trusted branch. Phase one never approves or merges."""

import hashlib
import json
import os
from pathlib import Path
import re
import sys
from datetime import datetime, timezone

try:
    from .risk_github import GitHub, JsonHttp, validate_https_url
    from .risk_policy import (
        AssessmentError, Waiting, CHECK_NAME, DISCLAIMER, ENGINE_VERSION, SHA_PATTERN,
        added_lines, current_copilot_reviews, fingerprint, is_expected_test_ci,
        parse_assessment, require_reviews, requires_manual_review, review_findings, test_assertions,
        unknown_assessment,
    )
except ImportError:
    from risk_github import GitHub, JsonHttp, validate_https_url
    from risk_policy import (
        AssessmentError, Waiting, CHECK_NAME, DISCLAIMER, ENGINE_VERSION, SHA_PATTERN,
        added_lines, current_copilot_reviews, fingerprint, is_expected_test_ci,
        parse_assessment, require_reviews, requires_manual_review, review_findings, test_assertions,
        unknown_assessment,
    )

SYSTEM_PROMPT = Path(__file__).with_name("review.md").read_text(encoding="utf-8") + """
Respond with ONE JSON object, no fences, prose, duplicate keys, or extra fields:
{"commit_sha":"<full supplied head SHA>","questions":{
"q1":{"status":"PASS|CONCERN|FAIL|UNKNOWN","reason":"nonempty","references":[]},
"q2":{"status":"PASS|CONCERN|FAIL|UNKNOWN","reason":"nonempty","references":[]},
"q3":{"status":"PASS|CONCERN|FAIL|UNKNOWN","reason":"nonempty","references":[]},
"q4":{"status":"PASS|CONCERN|FAIL|UNKNOWN","reason":"nonempty","references":[]},
"q5":{"status":"PASS|CONCERN|FAIL|UNKNOWN","reason":"nonempty","references":[]}},
"finding_dispositions":[{"finding_id":"<supplied ID>",
"disposition":"fixed|technically_justified|unresolved|unverifiable",
"reason":"nonempty","references":[]}]}
Each references array MUST be nonempty. Reference captured code with
{"path":"exact path","line":1,"commit_sha":"full base/head SHA"}, or captured
metadata with {"kind":"review|review_comment|issue_comment|thread|thread_comment|check|status",
"id":"exact supplied ID"}. Q1 must cite a current Copilot review. Q2, Q3, Q5 need HEAD code references.
Q4 must cite the supplied Tests check id and, for PASS, a frontend/*.test.js
assertion on HEAD from test_assertions. For each new test cite its NEW assertion.
Return exactly one disposition per review_items entry,
using its id verbatim. Handled items require HEAD code references.
Reasons must be at most 2000 characters. Do not invent paths, lines, IDs or evidence.
Do not supply risk: the trusted engine computes it independently.
"""


REVIEW_HASH = hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest()


class Model:
    def __init__(self, http, environment):
        self.http = http
        self.key = environment.get("AIVAR_API_KEY", "")
        self.name = environment.get("AIVAR_MODEL", "")
        base_url = environment.get("AIVAR_BASE_URL", "")
        self.configuration_error = None
        try:
            self.base_url = validate_https_url(base_url)
        except AssessmentError:
            self.base_url = "<invalid>"
            self.configuration_error = "Aivar requires a configured HTTPS base URL."
        if not self.key or not self.name:
            self.configuration_error = "Aivar API key and model must be configured."

    @property
    def identity(self):
        configuration = json.dumps([self.base_url, self.name]).encode("utf-8")
        return {
            "sha256": hashlib.sha256(configuration).hexdigest(),
            "review_sha256": REVIEW_HASH,
        }

    def assess(self, context):
        if self.configuration_error:
            raise AssessmentError(self.configuration_error)
        if not current_copilot_reviews(context):
            raise AssessmentError("No submitted Copilot review matches the head SHA.")
        files = context["pr"]["changed_files"]
        payload = {
            "model": self.name, "temperature": 0,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps({
                    "context": context,
                    "review_items": review_findings(context),
                    "test_assertions": test_assertions(context),
                    "added_lines": {file["filename"]: added_lines(file) for file in files},
                    "outside_pilot_scope": [file["filename"] for file in files if requires_manual_review(file)],
                    "verified_test_ids": [item["id"] for item in context["ci"] if is_expected_test_ci(item, context)],
                }, sort_keys=True)},
            ],
            "response_format": {"type": "json_object"},
        }
        response = self.http.request(
            "POST", self.base_url + "/chat/completions", self.key, payload,
        )
        try:
            choices = response["choices"]
            if len(choices) != 1 or choices[0].get("finish_reason") != "stop":
                raise AssessmentError("Model response is incomplete.")
            content = choices[0]["message"]["content"]
            if not isinstance(content, str) or len(content.encode("utf-8")) > 65536:
                raise AssessmentError("Invalid model response size.")
        except (TypeError, KeyError, AttributeError):
            raise AssessmentError("Invalid model response envelope.") from None

        return parse_assessment(content, context)


def gate_status(assessment, stale):
    if stale:
        return "WAITING"

    return "APPROVED" if assessment["risk"] == "LOW" else "MANUAL_REVIEW"


def comment_cell(value):
    # Keep model output inside a single Markdown cell without links or mentions.
    text = " ".join(value.split())[:600]
    return re.sub(r"[^\w .,!?():-]", lambda match: f"&#{ord(match[0])};", text)[:1200]


def gate_comment(head, status, assessment=None, reason=None):
    lines = [f"### Approval Gate · {status} · Observasjonsmodus", ""]
    if reason:
        return "\n".join(lines + [comment_cell(reason)])

    questions = assessment["questions"]
    labels = ("Review-funn", "Formål og konsekvenser", "Risiko", "Tester", "Gjenværende tvil")
    rows = [(label, questions[f"q{index}"]) for index, label in enumerate(labels, 1)]
    if status == "APPROVED":
        lines.append("PR-en ville blitt godkjent automatisk.")
    elif assessment["risk"] == "UNKNOWN" and len({q["reason"] for q in questions.values()}) == 1:
        lines.append("Vurderingen kunne ikke fullføres. Se detaljer.")
    else:
        seen = set()
        for label, item in rows:
            if item["status"] == "PASS":
                continue
            text = " ".join(item["reason"].split())
            brief = re.split(r"(?<=[.!?])\s+", text, maxsplit=1)[0]
            if len(brief) > 120:
                brief = brief[:117].rsplit(" ", 1)[0] + "…"
            if brief not in seen:
                lines.append(f"- **{label}** · {comment_cell(brief)}")
                seen.add(brief)

    lines.extend([
        "", "<details>", "<summary>Vis detaljer</summary>", "",
        f"Risiko **{assessment['risk']}** · Commit `{head}` · Ingen godkjenning er gitt i GitHub.",
        "", "| Vurdering | Resultat | Begrunnelse |", "|---|---|---|",
    ])
    for label, item in rows:
        lines.append(f"| {label} | {item['status']} | {comment_cell(item['reason'])} |")

    findings = assessment["finding_dispositions"]
    if findings:
        lines.extend(["", "**Gjennomgang av review og svar**", ""])
        for item in findings[:15]:
            lines.append(f"- {comment_cell(item['finding_id'])} · {item['disposition']} · "
                         + comment_cell(item["reason"]))

    lines.extend(["", "Se PR risk assessment for alle funn og kildehenvisninger.", "", "</details>"])
    return "\n".join(lines)


def assessment_summary(assessment, context_fingerprint, identity, stale=False):
    lines = [
        "## Risk: " + assessment["risk"], DISCLAIMER, gate_status(assessment, stale),
        "", "Commit: `" + assessment["commit_sha"] + "`",
        "Evidence fingerprint: `" + context_fingerprint + "`",
        "Engine: `" + ENGINE_VERSION + "`",
        "Model/configuration: `" + json.dumps(identity, sort_keys=True) + "`",
    ]
    if stale:
        lines.extend(["", "STALE: context changed; reassessment is required."])
    for name, question in assessment["questions"].items():
        lines.extend([
            "", "### " + name.upper() + ": " + question["status"],
            question["reason"], "Evidence: " + json.dumps(question["references"], sort_keys=True),
        ])
    for disposition in assessment["finding_dispositions"]:
        lines.extend([
            "", "Finding `" + disposition["finding_id"] + "`: " + disposition["disposition"],
            disposition["reason"], "Evidence: " + json.dumps(disposition["references"], sort_keys=True),
        ])

    return "\n".join(lines)


def reusable_assessment(checks, context_fingerprint, context):
    # An older LOW must not outlive a later failed or inconclusive assessment.
    latest = max((check for check in checks if check.get("name") == CHECK_NAME
                  and check.get("head_sha") == context["pr"]["head_sha"]
                  and (check.get("app") or {}).get("slug") == "github-actions"),
                 key=lambda check: check["id"], default=None)
    if not latest or latest.get("external_id") != context_fingerprint:
        return None
    if latest.get("status") != "completed" or latest.get("conclusion") != "neutral":
        return None

    output = latest.get("output") or {}
    try:
        result = parse_assessment(output.get("text", ""), context)
    except AssessmentError:
        return None

    if result["risk"] != "UNKNOWN" and output.get("title") == "Risk: " + result["risk"]:
        return result

    return None


def write_artifacts(number, assessment, context_fingerprint, identity, stale, outcome, directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    record = dict(assessment)
    record.update({
        "pr_number": number, "fingerprint": context_fingerprint,
        "model": identity, "engine_version": ENGINE_VERSION,
        "stale": stale, "outcome": outcome, "phase": 1,
        "approval": DISCLAIMER, "gate": gate_status(assessment, stale),
    })
    destination = directory / ("pr-" + str(number) + ".json")
    destination.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    summary = assessment_summary(assessment, context_fingerprint, identity, stale)
    (directory / ("pr-" + str(number) + "-summary.md")).write_text(summary + "\n", encoding="utf-8")
    audit = {
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "pr_number": number, "commit_sha": assessment["commit_sha"],
        "fingerprint": context_fingerprint, "risk": assessment["risk"],
        "stale": stale, "outcome": outcome, "engine": ENGINE_VERSION, "model": identity,
    }
    with (directory / "audit.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(audit, sort_keys=True) + "\n")

    return summary


def assess_pull_request(github, model, number, force=False, directory="risk-results", pending=None):
    def comment(status, assessment=None, reason=None):
        body = gate_comment(head, status, assessment, reason)
        create = status != "WAITING"
        if pending is None:
            github.update_gate_comment(number, body, create=create)
        else:
            pending.append({
                "number": number, "head": head, "base": initial["base"]["sha"],
                "body": body, "create": create, "status": status,
                "fingerprint": context_fingerprint, "identity": model.identity,
            })

    previous = None
    context = None
    head = "unknown"
    context_fingerprint = fingerprint({"pr_number": number, "incomplete": True}, model.identity)
    stale = False
    try:
        initial = github.pull_request(number)
        head = initial["head"]["sha"]
        if not SHA_PATTERN.fullmatch(head):
            raise AssessmentError("PR head SHA is invalid.")
        if initial.get("state") != "open":
            return "closed"
        if initial.get("draft"):
            raise Waiting("PR-en er fortsatt et utkast.")

        context, own_checks = github.capture(number, require_ready=True)
        head = context["pr"]["head_sha"]
        context_fingerprint = fingerprint(context, model.identity)
        previous = None if force else reusable_assessment(own_checks, context_fingerprint, context)
        assessment = previous if previous is not None else model.assess(context)
        fresh_context, _ = github.capture(number)
        if fingerprint(fresh_context, model.identity) != context_fingerprint:
            stale = True
            assessment = unknown_assessment(head, "PR head, base, review, thread, source or CI context changed; reassess.")
    except Waiting as wait:
        try:
            comment("WAITING", reason=str(wait))
        except AssessmentError:
            return "publication_failed"
        return "WAITING · " + str(wait)
    except AssessmentError as error:
        assessment = unknown_assessment(head, str(error))
    except (KeyError, TypeError, ValueError, AttributeError):
        assessment = unknown_assessment(head, "Incomplete or invalid assessment context.")

    summary = write_artifacts(
        number, assessment, context_fingerprint, model.identity,
        stale, "prepared", directory,
    )
    try:
        if not SHA_PATTERN.fullmatch(head):
            raise AssessmentError("No captured head SHA is available for a Check.")
        # Last head/base check narrows the unavoidable race between API reads and writes.
        latest = github.pull_request(number)
        if (
            latest["head"]["sha"] != head
            or latest.get("state") != "open" or latest.get("draft")
            or (context is not None and latest["base"]["sha"] != context["pr"]["base_sha"])
        ):
            stale = True
            assessment = unknown_assessment(head, "PR state or commits changed before publication.")
            summary = assessment_summary(assessment, context_fingerprint, model.identity, stale)

        if previous is assessment and not stale:
            outcome = "deduplicated"
        else:
            github.publish_check(head, context_fingerprint, assessment, summary)
            outcome = "published"

        status = gate_status(assessment, stale)
        reason = "Grunnlaget har endret seg. Venter på ny vurdering." if stale else None
        if latest.get("state") == "open":
            comment(status, assessment, reason)
    except (AssessmentError, KeyError, TypeError, AttributeError):
        assessment = unknown_assessment(head, "Gate publication failed; human approval is still required.")
        outcome = "publication_failed"

    write_artifacts(number, assessment, context_fingerprint, model.identity, stale, outcome, directory)
    return outcome


def publish_comments(github, pending):
    for item in pending:
        number = item["number"]
        if type(number) is not int or number <= 0:
            raise AssessmentError("Invalid PR number.")

        latest = github.pull_request(number)
        if latest["state"] != "open":
            continue

        head = latest["head"]["sha"]
        stale = head != item["head"] or latest["base"]["sha"] != item["base"] or latest.get("draft")
        if not stale and item["status"] == "APPROVED":
            try:
                fresh, _ = github.capture(number, require_ready=True)
                identity = {**item["identity"], "review_sha256": REVIEW_HASH}
                stale = fingerprint(fresh, identity) != item["fingerprint"]
            except (Waiting, AssessmentError):
                stale = True
        elif not stale and item["create"]:
            try:
                require_reviews({
                    "pr": {"head_sha": head}, "reviews": github.pages(f"/pulls/{number}/reviews"),
                    "threads": github.threads(number),
                })
            except Waiting:
                stale = True

        if stale:
            text = gate_comment(head, "WAITING", reason="Venter på en ny vurdering.")
            github.update_gate_comment(number, text, create=False)
        else:
            github.update_gate_comment(number, item["body"], create=item["create"])


def main(environment=None):
    environment = os.environ if environment is None else environment
    http = JsonHttp()
    model = Model(http, environment)
    try:
        token = environment.get("GITHUB_TOKEN", "")
        if not token:
            raise AssessmentError("GITHUB_TOKEN is required.")
        github = GitHub(
            http, token, environment.get("GITHUB_REPOSITORY", ""),
            environment.get("GITHUB_API_URL", "https://api.github.com"),
            environment.get("GITHUB_GRAPHQL_URL", "https://api.github.com/graphql"),
        )
        if environment.get("GATE_PUBLISH") == "true":
            publish_comments(github, json.loads(Path("risk-results/comments.json").read_text(encoding="utf-8")))
            return 0

        requested = environment.get("PR_NUMBER", "")
        if requested and (
            not re.fullmatch(r"[1-9][0-9]*", requested)
            or len(requested) > 10 or int(requested) > 2147483647
        ):
            raise AssessmentError("PR_NUMBER must be a positive GitHub PR number.")
        numbers = [int(requested)] if requested else github.open_pull_requests()
        force = environment.get("RISK_FORCE", "").lower() == "true"
        pending = []
        failed = False
        for number in numbers:
            outcome = assess_pull_request(github, model, number, force, pending=pending)
            failed = failed or outcome == "publication_failed"
            # No model response, PR body, code, endpoint or exception text reaches stdout.
            print("PR " + str(number) + ": " + outcome)
        directory = Path("risk-results")
        directory.mkdir(exist_ok=True)
        (directory / "comments.json").write_text(json.dumps(pending), encoding="utf-8")

        return 1 if failed else 0
    except AssessmentError:
        write_artifacts(
            0, unknown_assessment("unknown", "Configuration or PR discovery failed."),
            fingerprint({"incomplete": True}, model.identity), model.identity,
            False, "configuration_failed", "risk-results",
        )
        print("Risk assessment unavailable; inspect risk-results artifacts.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
