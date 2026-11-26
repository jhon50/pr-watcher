"""Thin wrappers around the `gh` CLI. All I/O is JSON where possible.

Per-PR functions take a PR key (see config.pr_key) and resolve the repo and
GitHub PR number from it, so callers never pass the repo separately.
"""
import json
import re
import subprocess

from . import config


# Hard cap on any single gh call. These run synchronously inside the async
# event loop, so a gh call that hangs (network stall, API blip, an auth prompt
# that never returns) would otherwise freeze the entire server until restart.
# On timeout we kill gh and raise so the caller/watcher handles it — watchers
# catch per-item and endpoints degrade rather than hang forever.
GH_TIMEOUT = 30


def _run(args, check=True):
    try:
        r = subprocess.run(
            args, capture_output=True, text=True, timeout=GH_TIMEOUT
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(
            f"gh timed out after {GH_TIMEOUT}s: {' '.join(args)}"
        )
    if check and r.returncode != 0:
        raise RuntimeError(f"gh failed: {' '.join(args)}\n{r.stderr}")
    return r.stdout.strip()


def _with_repo(pr, repo):
    """Re-key a gh PR dict (`number` becomes the PR key) and tag its repo."""
    pr["gh_number"] = pr["number"]
    pr["number"] = config.pr_key(repo, pr["number"])
    pr["repo"] = repo
    pr["repo_label"] = config.repo_label(repo)
    return pr


def list_open_prs():
    prs = []
    for repo in config.repos():
        out = _run([
            "gh", "pr", "list", "--repo", repo, "--state", "open", "--limit", "50",
            "--json", "number,author,title,isDraft,headRefOid,url",
        ])
        prs += [_with_repo(p, repo) for p in json.loads(out)]
    return prs


def list_my_open_prs(login):
    """Return the user's own open PRs with review status.

    reviewDecision is GitHub's summary: APPROVED | CHANGES_REQUESTED |
    REVIEW_REQUIRED | "". Note a plain COMMENTED review does NOT set a
    decision — so a PR that people have actively commented on still reports
    "" here. We surface `commenters` (distinct non-self reviewers who left a
    COMMENTED review) so the UI can say "in review" instead of the misleading
    "no reviewers". approvals/changes_requested are raw counts for context.
    """
    prs = []
    for repo in config.repos():
        out = _run([
            "gh", "pr", "list", "--repo", repo, "--author", login,
            "--state", "open", "--limit", "50",
            "--json", "number,title,url,isDraft,reviewDecision,reviews",
        ])
        prs += [_with_repo(p, repo) for p in json.loads(out)]
    result = []
    for p in prs:
        reviews = p.get("reviews") or []
        approvals = sum(1 for r in reviews if r.get("state") == "APPROVED")
        changes = sum(1 for r in reviews if r.get("state") == "CHANGES_REQUESTED")
        commenters = {
            (r.get("author") or {}).get("login")
            for r in reviews
            if r.get("state") == "COMMENTED"
            and (r.get("author") or {}).get("login")
            and (r.get("author") or {}).get("login") != login
        }
        human_commenters = {c for c in commenters if not config.is_bot(c)}
        bot_commenters = commenters - human_commenters
        # Comments a real person left anywhere on the PR (inline + issue thread),
        # excluding you and bots — the "someone commented, go look" signal.
        try:
            human_comments = human_comment_count(p["number"], login)
        except Exception:
            human_comments = 0
        result.append({
            "number": p["number"],
            "gh_number": p["gh_number"],
            "repo": p["repo"],
            "repo_label": p["repo_label"],
            "title": p["title"],
            "url": p["url"],
            "is_draft": bool(p.get("isDraft")),
            "review_decision": p.get("reviewDecision") or "",
            "approvals": approvals,
            "changes_requested": changes,
            "commenters": len(commenters),
            "human_commenters": len(human_commenters),
            "bot_commenters": len(bot_commenters),
            "human_comments": human_comments,
        })
    order = config.repos()
    result.sort(key=lambda p: (order.index(p["repo"]), -p["gh_number"]))
    return result


def human_comment_count(number, self_login):
    """Count human comments on a PR that still need the author's attention.

    "Addressed" comments don't count:
      - inline review comments in a RESOLVED thread
      - inline comments in a thread where YOUR reply is the last word
        (you answered; it only counts again if they come back)
      - PR-conversation comments older than your latest reply there

    Bots (config.is_bot — `[bot]`/`app/` logins plus configured plain-login
    bots like cezbot) and your own comments never count.
    """
    pr_repo, n = config.split_key(number)
    total = 0

    # Inline review threads — resolution state only exists in GraphQL.
    try:
        owner, name = pr_repo.split("/", 1)
        out = _run([
            "gh", "api", "graphql",
            "-f", f"owner={owner}", "-f", f"name={name}",
            "-F", f"number={n}",
            "-f", "query=query($owner:String!,$name:String!,$number:Int!){"
                  "repository(owner:$owner,name:$name){pullRequest(number:$number){"
                  "reviewThreads(first:100){nodes{isResolved "
                  "comments(first:50){nodes{author{login}}}}}}}}",
        ])
        threads = (
            json.loads(out)["data"]["repository"]["pullRequest"]
            ["reviewThreads"]["nodes"] or []
        )
        for t in threads:
            if t.get("isResolved"):
                continue
            logins = [
                (c.get("author") or {}).get("login") or ""
                for c in (t.get("comments") or {}).get("nodes") or []
            ]
            logins = [l for l in logins if l]
            if not logins or logins[-1] == self_login:
                continue
            total += sum(
                1 for l in logins
                if l != self_login and not config.is_bot(l)
            )
    except Exception:
        pass

    # PR conversation thread — count human comments newer than your last reply.
    try:
        out = _run([
            "gh", "api", "--paginate",
            f"repos/{pr_repo}/issues/{n}/comments",
            "--jq", r'.[] | "\(.user.login)\t\(.created_at)"',
        ])
        rows = [
            line.split("\t", 1) for line in out.splitlines() if "\t" in line
        ]
        my_last = max(
            (at for login, at in rows if login == self_login), default=""
        )
        total += sum(
            1 for login, at in rows
            if login != self_login and not config.is_bot(login) and at > my_last
        )
    except Exception:
        pass

    return total


def get_pr(number):
    pr_repo, n = config.split_key(number)
    out = _run([
        "gh", "pr", "view", str(n), "--repo", pr_repo,
        "--json", "number,author,title,isDraft,headRefOid,url,body",
    ])
    return json.loads(out)


def pr_state(number):
    """Return 'OPEN' | 'CLOSED' | 'MERGED' for a PR (uppercase, matches gh)."""
    pr_repo, n = config.split_key(number)
    out = _run([
        "gh", "pr", "view", str(n), "--repo", pr_repo,
        "--json", "state",
        "--jq", ".state",
    ])
    return (out or "").strip().upper()


def is_draft(number):
    """Return True if the PR is currently a draft."""
    pr_repo, n = config.split_key(number)
    out = _run([
        "gh", "pr", "view", str(n), "--repo", pr_repo,
        "--json", "isDraft",
        "--jq", ".isDraft",
    ])
    return out.strip().lower() == "true"


def approvals_count(number):
    pr_repo, n = config.split_key(number)
    out = _run([
        "gh", "api", f"repos/{pr_repo}/pulls/{n}/reviews",
        "--jq", "[.[] | select(.state == \"APPROVED\")] | length",
    ])
    return int(out or "0")


def self_reviews(number, login):
    pr_repo, n = config.split_key(number)
    out = _run([
        "gh", "api", f"repos/{pr_repo}/pulls/{n}/reviews",
        "--jq", f"[.[] | select(.user.login == \"{login}\")] | length",
    ])
    return int(out or "0")


def has_human_review_activity(number, self_login, author_login=None):
    """True if any human OTHER than self and the PR author has reviewed/commented.

    Covers: PR-level reviews (COMMENTED, CHANGES_REQUESTED, APPROVED), inline
    review comments, and issue (PR thread) comments. Excludes self, the PR
    author (their own comments don't count as someone-else-reviewing), and
    any bot (type=Bot, login ending in '[bot]', or login starting with 'app/').
    """
    pr_repo, n = config.split_key(number)
    excluded = [self_login]
    if author_login:
        excluded.append(author_login)
    excluded_json = json.dumps(excluded)
    bot_filter = (
        f"(.user.login as $l | {excluded_json} | index($l) | not) "
        "and .user.type != \"Bot\" "
        "and (.user.login | endswith(\"[bot]\") | not) "
        "and (.user.login | startswith(\"app/\") | not)"
    )
    reviews = _run([
        "gh", "api", f"repos/{pr_repo}/pulls/{n}/reviews",
        "--jq", f"[.[] | select({bot_filter})] | length",
    ])
    if int(reviews or "0") > 0:
        return True
    inline = _run([
        "gh", "api", "--paginate", f"repos/{pr_repo}/pulls/{n}/comments",
        "--jq", f"[.[] | select({bot_filter})] | length",
    ])
    if int(inline or "0") > 0:
        return True
    issues = _run([
        "gh", "api", "--paginate", f"repos/{pr_repo}/issues/{n}/comments",
        "--jq", f"[.[] | select({bot_filter})] | length",
    ])
    return int(issues or "0") > 0


def latest_commit_date(number):
    pr_repo, n = config.split_key(number)
    return _run([
        "gh", "api", f"repos/{pr_repo}/pulls/{n}/commits",
        "--jq", ".[-1].commit.committer.date",
    ])


def latest_commit_sha(number):
    pr_repo, n = config.split_key(number)
    return _run([
        "gh", "api", f"repos/{pr_repo}/pulls/{n}",
        "--jq", ".head.sha",
    ])


def issue_comments_from_others(number, self_login):
    pr_repo, n = config.split_key(number)
    out = _run([
        "gh", "api", f"repos/{pr_repo}/issues/{n}/comments",
        "--jq", f"[.[] | select(.user.login != \"{self_login}\" and .user.type != \"Bot\")] | length",
    ])
    return int(out or "0")


def latest_issue_comment_at(number, self_login):
    """Max updated_at across issue comments written by anyone other than self.

    Returns ISO string or empty string if none.
    """
    pr_repo, n = config.split_key(number)
    return _run([
        "gh", "api", "--paginate", f"repos/{pr_repo}/issues/{n}/comments",
        "--jq", (
            f"[.[] | select(.user.login != \"{self_login}\" "
            "and .user.type != \"Bot\") | .updated_at] | max // \"\""
        ),
    ])


def fetch_all_review_comments(number):
    """Return every inline review comment on the PR (needed to find reply threads)."""
    pr_repo, n = config.split_key(number)
    out = _run([
        "gh", "api", "--paginate", f"repos/{pr_repo}/pulls/{n}/comments",
    ])
    # gh --paginate concatenates JSON arrays by stripping brackets; handle both.
    out = out.strip()
    if not out:
        return []
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        # Paginated output may be `[...][...]` — merge.
        parts = re.findall(r"\[.*?\](?=\s*\[|\s*$)", out, re.DOTALL)
        merged = []
        for p in parts:
            merged.extend(json.loads(p))
        return merged


def latest_review_comment_at(number, self_login):
    """Max updated_at across INLINE (pull-request review) comments from others.

    These are replies threaded under a specific line — where authors usually
    respond to review feedback.
    """
    pr_repo, n = config.split_key(number)
    return _run([
        "gh", "api", "--paginate", f"repos/{pr_repo}/pulls/{n}/comments",
        "--jq", (
            f"[.[] | select(.user.login != \"{self_login}\" "
            "and .user.type != \"Bot\") | .updated_at] | max // \"\""
        ),
    ])


def diff_file_paths(number):
    """Return the set of file paths that are part of this PR's diff.

    Used to validate that a finding's `file` actually resolves to a changed
    file in the PR — GitHub's inline-comment endpoint returns 422
    "could not be resolved" if it doesn't, so we drop those findings up
    front instead of letting them rot as unpostable rows.
    """
    pr_repo, n = config.split_key(number)
    out = _run([
        "gh", "api", "--paginate", f"repos/{pr_repo}/pulls/{n}/files",
        "--jq", ".[].filename",
    ])
    return {line for line in out.splitlines() if line}


def post_inline_comment(number, body, path, line, commit_sha):
    """Returns the created comment id."""
    pr_repo, n = config.split_key(number)
    r = subprocess.run(
        [
            "gh", "api", f"repos/{pr_repo}/pulls/{n}/comments",
            "-f", f"body={body}",
            "-f", f"path={path}",
            "-F", f"line={line}",
            "-f", "side=RIGHT",
            "-f", f"commit_id={commit_sha}",
        ],
        capture_output=True, text=True, timeout=GH_TIMEOUT,
    )
    if r.returncode != 0:
        # gh's stderr is just "gh: Validation Failed (HTTP 422)". The detailed
        # message ("line must be part of the diff", field-level errors, etc.)
        # lives in the response JSON, which gh prints to stdout on 4xx. Surface
        # both so the user can act on the actual cause.
        stderr_msg = (r.stderr or "").strip()
        body_msg = ""
        if r.stdout:
            try:
                payload = json.loads(r.stdout)
                pieces = []
                if payload.get("message"):
                    pieces.append(payload["message"])
                for err in payload.get("errors") or []:
                    if isinstance(err, dict):
                        # GitHub returns either {"message": "..."} or
                        # {"resource": "...", "field": "...", "code": "..."}
                        if err.get("message"):
                            pieces.append(err["message"])
                        else:
                            pieces.append(
                                f"{err.get('resource', '?')}.{err.get('field', '?')}: "
                                f"{err.get('code', '?')}"
                            )
                    else:
                        pieces.append(str(err))
                if payload.get("documentation_url"):
                    pieces.append(payload["documentation_url"])
                body_msg = " — " + " | ".join(pieces) if pieces else ""
            except (ValueError, TypeError):
                body_msg = " — " + r.stdout.strip()
        raise RuntimeError(
            f"inline post failed for {path}:{line} @ {commit_sha[:7]}: "
            f"{stderr_msg}{body_msg}"
        )
    data = json.loads(r.stdout)
    return data["id"]


def post_request_changes_comment(number, body, path, line, commit_sha):
    """Post an inline comment as a REQUEST_CHANGES review.

    Creates a single-comment review submitted with event=REQUEST_CHANGES, so
    the PR's reviewDecision flips to CHANGES_REQUESTED. Returns the created
    inline comment id (same contract as post_inline_comment, so follow-up
    reply tracking works unchanged).

    GitHub docs say the review body is required for REQUEST_CHANGES, but a
    review that carries inline comments is accepted without one (matches the
    web UI). We try without a body first and fall back to a stub if the API
    rejects it.
    """
    pr_repo, n = config.split_key(number)
    def _submit(review_body):
        payload = {
            "commit_id": commit_sha,
            "event": "REQUEST_CHANGES",
            "comments": [
                {"path": path, "line": line, "side": "RIGHT", "body": body},
            ],
        }
        if review_body is not None:
            payload["body"] = review_body
        return subprocess.run(
            ["gh", "api", f"repos/{pr_repo}/pulls/{n}/reviews",
             "--input", "-"],
            input=json.dumps(payload),
            capture_output=True, text=True, timeout=GH_TIMEOUT,
        )

    r = _submit(None)
    if r.returncode != 0 and "body" in (r.stdout or "").lower():
        r = _submit("see inline comment.")
    if r.returncode != 0:
        raise RuntimeError(
            f"request-changes post failed for {path}:{line} @ {commit_sha[:7]}: "
            f"{(r.stderr or '').strip()} {(r.stdout or '').strip()}"
        )
    review_id = json.loads(r.stdout)["id"]
    out = _run([
        "gh", "api",
        f"repos/{pr_repo}/pulls/{n}/reviews/{review_id}/comments",
        "--jq", ".[0].id",
    ])
    return int(out)


def approve_pr(number, body=None):
    pr_repo, n = config.split_key(number)
    cmd = ["gh", "pr", "review", str(n), "--repo", pr_repo, "--approve"]
    if body:
        cmd += ["--body", body]
    _run(cmd)
