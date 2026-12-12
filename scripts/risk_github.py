"""Bounded GitHub collection using only trusted, constructed API endpoints."""

import base64
import json
import re
import urllib.error
import urllib.parse
import urllib.request

try:
    from .risk_policy import (
        AssessmentError, EXPECTED_CI_NAME, EXPECTED_CI_WORKFLOW, EXPECTED_TEST_JOB,
        NOTIFICATION_CHECKS, SHA_PATTERN, Waiting, ci_status, require_reviews,
    )
except ImportError:
    from risk_policy import (
        AssessmentError, EXPECTED_CI_NAME, EXPECTED_CI_WORKFLOW, EXPECTED_TEST_JOB,
        NOTIFICATION_CHECKS, SHA_PATTERN, Waiting, ci_status, require_reviews,
    )

MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_CONTEXT_BYTES = 1024 * 1024
MAX_SOURCE_FILES = 100
MAX_PAGES = 5
MAX_REQUESTS = 1200
PAGE_SIZE = 100


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        raise AssessmentError("HTTP redirects are not permitted.")


def validate_https_url(url):
    if not isinstance(url, str) or any(character.isspace() for character in url):
        raise AssessmentError("A trusted HTTPS endpoint is required.")
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except ValueError:
        raise AssessmentError("A trusted HTTPS endpoint is required.") from None
    if (
        parsed.scheme != "https" or not parsed.hostname or parsed.username
        or parsed.password or parsed.query or parsed.fragment
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise AssessmentError("A trusted HTTPS endpoint is required.")

    return url.rstrip("/")


class JsonHttp:
    def __init__(self):
        self.opener = urllib.request.build_opener(NoRedirect())
        self.calls = 0

    def request(self, method, url, token, payload=None):
        self.calls += 1
        if self.calls > MAX_REQUESTS:
            raise AssessmentError("Network request budget exceeded.")

        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            url, data=data, method=method,
            headers={
                "Authorization": "Bearer " + token,
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "phase1-risk-assessment",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with self.opener.open(request, timeout=30) as response:
                body = response.read(MAX_RESPONSE_BYTES + 1)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise AssessmentError("HTTP response exceeded the size limit.")
                return json.loads(body)
        except AssessmentError:
            raise
        except urllib.error.HTTPError as error:
            failure = f"HTTP {error.code}"
            error.close()
        except ValueError:
            failure = "Invalid JSON response"
        except (urllib.error.URLError, OSError):
            failure = "Network error"

        # Never include the model endpoint, query, headers, response body or exception message.
        target = urllib.parse.urlsplit(url)
        endpoint = "Aivar /chat/completions"
        if target.hostname == "api.github.com" and target.path == "/graphql":
            endpoint = "GitHub /graphql"
        elif target.hostname == "api.github.com" and target.path.startswith("/repos/") and not target.path.endswith("/chat/completions"):
            endpoint = "GitHub " + target.path

        message = f"{method} {endpoint} failed ({failure})"
        print(message)
        raise AssessmentError(message) from None


GATE_MARKER = "<!-- approval-gate:v1 -->"


def is_gate_comment(comment):
    author = comment.get("user") or {}
    return (
        author.get("login") == "github-actions[bot]" and author.get("type") == "Bot"
        and comment.get("body", "").startswith(GATE_MARKER)
    )


class GitHub:
    def __init__(self, http, token, repository, api_url, graphql_url):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
            raise AssessmentError("Invalid GitHub repository configuration.")
        self.http = http
        self.token = token
        self.repository = repository
        self.api_url = validate_https_url(api_url)
        self.graphql_url = validate_https_url(graphql_url)
        self.repo_path = "/repos/" + repository
        self.context_bytes = None

    def bound_context_response(self, response):
        if self.context_bytes is not None:
            self.context_bytes += len(json.dumps(response).encode("utf-8"))
            if self.context_bytes > MAX_CONTEXT_BYTES:
                raise AssessmentError("Captured API context exceeds the size limit.")

        return response

    def rest(self, path, method="GET", payload=None):
        response = self.http.request(method, self.api_url + self.repo_path + path, self.token, payload)
        return self.bound_context_response(response)

    def pages(self, path, key=None):
        items = []
        separator = "&" if "?" in path else "?"
        for page in range(1, MAX_PAGES + 1):
            response = self.rest(path + separator + "per_page=100&page=" + str(page))
            batch = response if key is None else response.get(key)
            if not isinstance(batch, list):
                raise AssessmentError("Invalid GitHub pagination response.")
            items.extend(batch)
            if len(batch) < PAGE_SIZE:
                return items

        raise AssessmentError("GitHub pagination exceeded the context limit.")

    def open_pull_requests(self):
        return [
            pr["number"] for pr in self.pages("/pulls?state=open&sort=created&direction=asc")
            if not pr.get("draft", False)
        ]

    def pull_request(self, number):
        return self.rest("/pulls/" + str(number))

    def graph(self, query, variables):
        response = self.http.request(
            "POST", self.graphql_url, self.token, {"query": query, "variables": variables},
        )
        self.bound_context_response(response)
        if response.get("errors") or not isinstance(response.get("data"), dict):
            raise AssessmentError("GitHub GraphQL context is incomplete.")

        return response["data"]

    def threads(self, number):
        owner, name = self.repository.split("/")
        threads = []
        cursor = None
        for _ in range(MAX_PAGES):
            data = self.graph(THREAD_QUERY, {
                "owner": owner, "name": name, "number": number, "cursor": cursor,
            })
            repository = data.get("repository") or {}
            pr = repository.get("pullRequest") or {}
            connection = pr.get("reviewThreads")
            if not isinstance(connection, dict):
                raise AssessmentError("Review threads are unavailable.")
            for node in connection["nodes"]:
                thread = dict(node)
                comments = thread.pop("comments")
                thread["comments"] = self.thread_comments(thread["id"], comments)
                threads.append(thread)
            page_info = connection["pageInfo"]
            if not page_info["hasNextPage"]:
                return threads
            next_cursor = page_info.get("endCursor")
            if not next_cursor or next_cursor == cursor:
                raise AssessmentError("Invalid review-thread pagination cursor.")
            cursor = next_cursor

        raise AssessmentError("Review-thread pagination exceeded the context limit.")

    def thread_comments(self, thread_id, connection):
        comments = list(connection["nodes"])
        for page in range(MAX_PAGES):
            page_info = connection["pageInfo"]
            if not page_info["hasNextPage"]:
                return comments
            if page == MAX_PAGES - 1 or not page_info.get("endCursor"):
                break
            old_cursor = page_info["endCursor"]
            data = self.graph(COMMENT_QUERY, {"id": thread_id, "cursor": old_cursor})
            connection = (data.get("node") or {}).get("comments")
            if not isinstance(connection, dict):
                raise AssessmentError("Review-thread comments are unavailable.")
            comments.extend(connection["nodes"])
            if connection["pageInfo"]["hasNextPage"] and connection["pageInfo"].get("endCursor") == old_cursor:
                break

        raise AssessmentError("Thread-comment pagination exceeded the context limit.")

    def sources(self, sha):
        tree = self.rest("/git/trees/" + sha + "?recursive=1")
        if tree.get("truncated") is not False or not isinstance(tree.get("tree"), list):
            raise AssessmentError("Repository tree is truncated or unavailable.")
        entries = [entry for entry in tree["tree"] if entry["type"] != "tree"]
        if len(entries) > MAX_SOURCE_FILES:
            raise AssessmentError("Repository exceeds the source-file limit.")
        sources = {}
        total_bytes = 0
        for entry in entries:
            if entry["type"] != "blob" or not SHA_PATTERN.fullmatch(entry["sha"]):
                raise AssessmentError("Unsupported repository entry.")
            if entry.get("size", 0) + total_bytes > MAX_CONTEXT_BYTES:
                raise AssessmentError("Repository exceeds the source-byte limit.")
            blob = self.rest("/git/blobs/" + entry["sha"])
            if blob.get("encoding") != "base64" or blob.get("sha") != entry["sha"]:
                raise AssessmentError("Invalid repository blob.")
            try:
                encoded = "".join(blob["content"].split())
                raw = base64.b64decode(encoded, validate=True)
                text = raw.decode("utf-8")
            except (ValueError, UnicodeError, KeyError):
                raise AssessmentError("Repository contains unsupported non-text source.") from None
            if "\x00" in text:
                raise AssessmentError("Repository contains unsupported binary source.")
            total_bytes += len(raw)
            if total_bytes > MAX_CONTEXT_BYTES:
                raise AssessmentError("Repository exceeds the source-byte limit.")
            sources[entry["path"]] = text

        return sources

    def checks(self, sha):
        # filter=all is essential: GitHub defaults to only the latest runs.
        return self.pages("/commits/" + sha + "/check-runs?filter=all", "check_runs")

    def test_provenance(self, sha, checks):
        candidates = {
            str(check["id"]): check for check in checks
            if check.get("name") == EXPECTED_TEST_JOB
            and check.get("head_sha") == sha
            and (check.get("app") or {}).get("slug") == "github-actions"
        }
        if not candidates:
            return {}

        workflow = self.rest("/actions/workflows/ci.yml")
        if workflow.get("path") != EXPECTED_CI_WORKFLOW or workflow.get("name") != EXPECTED_CI_NAME:
            return {}
        workflow_id = workflow.get("id")
        if type(workflow_id) is not int or workflow_id <= 0:
            raise AssessmentError("CI workflow identity is unavailable.")
        runs = self.pages("/actions/workflows/" + str(workflow_id) + "/runs?head_sha=" + sha, "workflow_runs")
        provenance = {}
        for run in runs:
            if not (
                run.get("workflow_id") == workflow_id and run.get("head_sha") == sha
                and run.get("name") == EXPECTED_CI_NAME
                and run.get("path", "").split("@", 1)[0] == EXPECTED_CI_WORKFLOW
                and (run.get("repository") or {}).get("full_name") == self.repository
            ):
                continue
            run_id = run.get("id")
            attempt = run.get("run_attempt")
            suite_id = run.get("check_suite_id")
            if not all(type(value) is int and value > 0 for value in (run_id, attempt, suite_id)):
                raise AssessmentError("CI workflow-run association is unavailable.")
            suite_checks = {
                check_id: check for check_id, check in candidates.items()
                if (check.get("check_suite") or {}).get("id") == suite_id
            }
            if not suite_checks:
                continue
            suite = self.rest("/check-suites/" + str(suite_id))
            if not (
                suite.get("id") == suite_id and suite.get("head_sha") == sha
                and (suite.get("app") or {}).get("slug") == "github-actions"
                and (suite.get("repository") or {}).get("full_name") == self.repository
            ):
                continue
            jobs = self.pages(
                "/actions/runs/" + str(run_id) + "/attempts/" + str(attempt) + "/jobs", "jobs",
            )
            for job in jobs:
                if not (
                    job.get("name") == EXPECTED_TEST_JOB and job.get("run_id") == run_id
                    and job.get("run_attempt") == attempt and job.get("head_sha") == sha
                ):
                    continue
                for check_id in suite_checks:
                    expected_url = self.api_url + self.repo_path + "/check-runs/" + check_id
                    if job.get("check_run_url") != expected_url:
                        continue
                    # Compare API-provided associations; never follow a response URL.
                    provenance[check_id] = {
                        "repository": self.repository, "workflow_id": workflow_id,
                        "workflow_path": workflow["path"], "workflow_name": workflow["name"],
                        "run_id": run_id, "run_attempt": attempt, "run_head_sha": run["head_sha"],
                        "run_status": run.get("status"), "run_conclusion": run.get("conclusion"),
                        "suite_id": suite_id, "suite_head_sha": suite["head_sha"],
                        "app_slug": suite["app"]["slug"], "check_run_id": check_id,
                        "job_id": job["id"], "job_head_sha": job["head_sha"],
                        "job_status": job.get("status"), "job_conclusion": job.get("conclusion"),
                    }

        return provenance

    def ci(self, sha, checks):
        ci = []
        latest_checks = {}
        for check in checks:
            if check["name"].lower() in NOTIFICATION_CHECKS:
                continue
            identity = (check["name"], (check.get("app") or {}).get("id"))
            previous = latest_checks.get(identity)
            if previous is None or check["id"] > previous["id"]:
                latest_checks[identity] = check
        test_provenance = self.test_provenance(sha, list(latest_checks.values()))
        for check in latest_checks.values():
            state = "UNKNOWN"
            if check.get("status") == "completed":
                conclusion = check.get("conclusion")
                if conclusion == "success":
                    state = "PASS"
                elif conclusion in {"failure", "cancelled", "timed_out", "action_required", "startup_failure", "stale"}:
                    state = "FAIL"
            ci.append({
                "kind": "check", "id": str(check["id"]), "sha": sha,
                "name": check["name"], "state": state,
                "status": check.get("status"), "conclusion": check.get("conclusion"),
                "app_id": (check.get("app") or {}).get("id"),
                "test_provenance": test_provenance.get(str(check["id"])),
            })
        latest_statuses = {}
        for status in self.pages("/commits/" + sha + "/statuses"):
            if status["context"].lower() in NOTIFICATION_CHECKS:
                continue
            previous = latest_statuses.get(status["context"])
            if previous is None or status["id"] > previous["id"]:
                latest_statuses[status["context"]] = status
        for status in latest_statuses.values():
            state = {"success": "PASS", "error": "FAIL", "failure": "FAIL"}.get(status["state"], "UNKNOWN")
            ci.append({
                "kind": "status", "id": str(status["id"]), "sha": sha,
                "name": status["context"], "state": state,
                "description": status.get("description"),
            })

        return ci

    def update_gate_comment(self, number, text, create):
        path = f"/issues/{number}/comments"
        body = GATE_MARKER + "\n" + text
        existing = next((item for item in self.pages(path) if is_gate_comment(item)), None)
        if existing is None:
            if create:
                self.rest(path, "POST", {"body": body})
        elif existing["body"] != body:
            self.rest(f"/issues/comments/{int(existing['id'])}", "PATCH", {"body": body})

    def capture(self, number, *, require_ready=False):
        self.context_bytes = 0
        try:
            pr = self.pull_request(number)
            head = pr["head"]["sha"]
            base = pr["base"]["sha"]
            if not SHA_PATTERN.fullmatch(head) or not SHA_PATTERN.fullmatch(base):
                raise AssessmentError("GitHub did not return full commit SHAs.")
            if pr.get("state") != "open" or pr.get("draft"):
                raise AssessmentError("PR is closed or draft.")
            reviews = self.pages(f"/pulls/{number}/reviews")
            threads = self.threads(number)
            if require_ready:
                require_reviews({"pr": {"head_sha": head}, "reviews": reviews, "threads": threads})

            own_checks = self.checks(head)
            ci = self.ci(head, own_checks)
            merge = pr.get("merge_commit_sha")
            if merge and merge != head:
                if not SHA_PATTERN.fullmatch(merge):
                    raise AssessmentError("Invalid merge commit SHA.")
                ci.extend(self.ci(merge, self.checks(merge)))
            if require_ready:
                status, reason = ci_status({
                    "ci": ci, "repository": self.repository,
                    "pr": {"head_sha": head, "merge_sha": merge},
                })
                if status != "PASS":
                    raise Waiting(reason)

            files = self.pages("/pulls/" + str(number) + "/files")
            if not files or len(files) != pr.get("changed_files"):
                raise AssessmentError("The changed file list is empty or incomplete.")
            for file in files:
                if file.get("changes", 0) and not isinstance(file.get("patch"), str):
                    raise AssessmentError("A changed file has no complete text patch.")
                patch_lines = file.get("patch", "").splitlines()
                additions = sum(line.startswith("+") for line in patch_lines)
                deletions = sum(line.startswith("-") for line in patch_lines)
                if additions != file.get("additions", 0) or deletions != file.get("deletions", 0):
                    raise AssessmentError("A changed file patch is truncated or incomplete.")
            context = {
                "repository": self.repository,
                "pr": {
                    "number": number, "title": pr["title"], "body": pr.get("body") or "",
                    "head_sha": head, "base_sha": base, "merge_sha": merge,
                    "changed_files": files,
                },
                "sources": {base: self.sources(base), head: self.sources(head)},
                "reviews": reviews,
                "review_comments": self.pages("/pulls/" + str(number) + "/comments"),
                "issue_comments": [
                    item for item in self.pages(f"/issues/{number}/comments")
                    if not is_gate_comment(item)
                ],
                "threads": threads, "ci": ci,
            }
            if len(json.dumps(context).encode("utf-8")) > MAX_CONTEXT_BYTES:
                raise AssessmentError("Complete context exceeds the size limit.")
            # PR file pagination is not SHA-addressed. Detect changes during collection.
            fresh = self.pull_request(number)
            if fresh["head"]["sha"] != head or fresh["base"]["sha"] != base:
                raise AssessmentError("PR commits changed during context collection.")
        except (KeyError, TypeError, AttributeError, ValueError):
            raise AssessmentError("GitHub context is incomplete or invalid.") from None
        finally:
            self.context_bytes = None

        return context, own_checks

    def publish_check(self, sha, fingerprint, assessment, summary):
        return self.rest("/check-runs", "POST", {
            "name": "PR risk assessment", "head_sha": sha,
            "external_id": fingerprint, "status": "completed",
            "conclusion": "action_required" if assessment["risk"] == "UNKNOWN" else "neutral",
            "output": {
                "title": "Risk: " + assessment["risk"],
                "summary": (summary if len(summary) <= 60000 else
                            summary[:59000] + "\nFull summary is available in risk-results artifacts."),
                "text": json.dumps({
                    key: value for key, value in assessment.items() if key != "risk"
                }, separators=(",", ":")),
            },
        })


COMMENT_FIELDS = """
    id databaseId body isCopilotCodeReview path position originalPosition line originalLine startLine
    originalStartLine diffHunk createdAt updatedAt
    author { login __typename }
    pullRequestReview { databaseId state submittedAt commit { oid } }
"""
THREAD_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $cursor) {
        nodes {
          id isResolved isOutdated path line startLine diffSide startDiffSide
          comments(first: 100) {
            nodes { %s }
            pageInfo { hasNextPage endCursor }
          }
        }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
""" % COMMENT_FIELDS
COMMENT_QUERY = """
query($id: ID!, $cursor: String) {
  node(id: $id) {
    ... on PullRequestReviewThread {
      comments(first: 100, after: $cursor) {
        nodes { %s }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
""" % COMMENT_FIELDS
