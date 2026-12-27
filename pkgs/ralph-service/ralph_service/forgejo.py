"""Forgejo API client, PR metadata reads, and review comment publication."""

import json
import urllib.request

from . import config
from .discussions import (
    _discussion_title_body as _discussion_title_body,
    _parse_time as _parse_time,
    _retrieved_at as _retrieved_at,
    _visible_before_cutoff as _visible_before_cutoff,
)
from .repository import current_head


def forgejo_request(bot_config, token, path, method="GET", data=None):
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/json",
        "User-Agent": "ralph/1.0",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        f"{bot_config.forgejo_api}{path}",
        data=json.dumps(data).encode() if data is not None else None,
        headers=headers,
        method=method,
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def pull_request_context(bot_config, token, number):
    pull = forgejo_request(bot_config, token, f"/pulls/{number}")
    if (
        not isinstance(pull, dict)
        or pull.get("number") != number
        or not isinstance(pull.get("base"), dict)
        or not isinstance(pull["base"].get("ref"), str)
        or not pull["base"]["ref"]
    ):
        raise ValueError("Forgejo returned invalid pull request")
    title, description = pull.get("title"), pull.get("body")
    if not isinstance(title, str) or not (
        description is None or isinstance(description, str)
    ):
        raise ValueError("Forgejo returned invalid pull request text")
    labels = pull.get("labels", [])
    if not isinstance(labels, list) or any(
        not isinstance(label, dict) or not isinstance(label.get("name"), str)
        for label in labels
    ):
        raise ValueError("Forgejo returned invalid pull request labels")
    return {
        "base_ref": pull["base"]["ref"],
        "title": title,
        "body": description or "",
        "labels": sorted({label["name"] for label in labels}),
        "draft": pull.get("draft") is True,
    }


def find_comment(bot_config, token, number, bot_login):
    page = 1
    marker_from_other_user = False
    seen_pages = set()
    found = None
    while True:
        comments = forgejo_request(
            bot_config, token, f"/issues/{number}/comments?limit=50&page={page}"
        )
        if not isinstance(comments, list):
            raise ValueError("Forgejo returned invalid comments")
        ids = tuple(comment.get("id") for comment in comments)
        if ids in seen_pages:
            break
        seen_pages.add(ids)
        for comment in comments:
            if bot_config.comment_marker in comment.get("body", ""):
                if comment.get("user", {}).get("login") == bot_login:
                    if found is not None:
                        raise ValueError(
                            "Multiple bot review comments require reconciliation"
                        )
                    found = comment
                else:
                    marker_from_other_user = True
        if len(comments) < 50:
            break
        page += 1
    if found is not None:
        return found
    if marker_from_other_user:
        raise ValueError("Review marker belongs to another user")
    return None


def engine_marker(engine_identity):
    if engine_identity is None:
        return None
    name = engine_identity.get("name") or "unknown"
    code = engine_identity.get("code_sha256") or "unknown"
    config = engine_identity.get("config_sha256") or "unknown"
    return f"<!-- ralph-engine:{name}:{code}:{config} -->"


def review_body(
    bot_config,
    base_sha,
    head_sha,
    content,
    *,
    merge_sha,
    report_id,
    report_url=None,
    history_url=None,
    engine_identity=None,
    review_fingerprint=None,
):
    # Public commit-pinned pages on the Forgejo mirror are scraper bait, so
    # code links point at the upstream GitHub repository when there is one.
    if bot_config.github_repository:
        code_url = f"https://github.com/{bot_config.github_repository}"
    else:
        code_url = bot_config.repository_url.rstrip("/")
    merge_marker = f"<!-- ralph-merge:{merge_sha} -->\n" if merge_sha else ""
    merge_note = (
        f" · target [`{base_sha[:12]}`](<{code_url}/commit/{base_sha}>) · merge `{merge_sha[:12]}`"
        if merge_sha
        else ""
    )
    report_link = f" · [Review report](<{report_url}>)" if report_url else ""
    if history_url:
        report_link += f" · [Previous reports](<{history_url}>)"
    permalink = f"\n[permalink](<{report_url}>)\n" if report_url else ""
    marker = engine_marker(engine_identity)
    identity_marker = f"{marker}\n" if marker else ""
    case_marker = (
        f"<!-- ralph-case:{review_fingerprint} -->\n" if review_fingerprint else ""
    )
    return (
        f"{bot_config.comment_marker}\n"
        f"{identity_marker}<!-- ralph-base:{base_sha} -->\n"
        f"<!-- ralph-head:{head_sha} -->\n"
        f"{merge_marker}<!-- ralph-report:{report_id} -->\n"
        f"{case_marker}\n{content.strip()}\n\n---\n\n"
        f"PR head: [`{head_sha[:12]}`](<{code_url}/commit/{head_sha}>)"
        f"{merge_note}{report_link}\n{permalink}"
    )


def comment_matches_head(comment, head_sha):
    return (
        comment is not None
        and f"<!-- ralph-head:{head_sha} -->"
        in comment.get("body", "").splitlines()[:5]
    )


def comment_matches_report(comment, head_sha, merge_sha, source_report_id):
    if not comment_matches_head(comment, head_sha):
        return False
    lines = comment["body"].splitlines()[:6]
    return (
        f"<!-- ralph-merge:{merge_sha} -->" in lines
        and f"<!-- ralph-report:{source_report_id} -->" in lines
    )


def comment_matches_engine(
    comment, base_sha, head_sha, engine_identity, review_fingerprint=None, *, merge_sha
):
    if comment is None:
        return False
    expected = engine_marker(engine_identity)
    lines = [line.strip() for line in comment.get("body", "").splitlines()[:5]]
    return (
        expected in lines
        and f"<!-- ralph-merge:{merge_sha} -->" in lines
        and f"<!-- ralph-base:{base_sha} -->" in lines
        and f"<!-- ralph-head:{head_sha} -->" in lines
        and (
            review_fingerprint is None
            or f"<!-- ralph-case:{review_fingerprint} -->"
            in comment.get("body", "").splitlines()[:7]
        )
    )


def reconcile_delivery(bot_config, token, number, bot_login, delivery):
    comment = find_comment(bot_config, token, number, bot_login)

    def lookup(path):
        try:
            item = forgejo_request(bot_config, token, path)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise
        if item.get("user", {}).get("login") != bot_login:
            raise ValueError("Delivery target no longer belongs to bot account")
        return item

    delivery.reconcile(comment, lookup)
    return comment, lookup


def publish_review(
    bot_config,
    token,
    number,
    bot_login,
    base_sha,
    head_sha,
    content,
    *,
    merge_sha,
    report_id,
    is_current,
    delivery,
    engine_identity=None,
    report_url=None,
    review_fingerprint=None,
    expected_context=None,
):
    comment, lookup = reconcile_delivery(bot_config, token, number, bot_login, delivery)
    delivery.check_hold()
    if delivery.finished():
        return "unchanged"
    repository_path = config.RepositoryPaths(".", bot_config.repo_id).report_relpath("")
    body = delivery.body(
        lambda: review_body(
            bot_config,
            base_sha,
            head_sha,
            content,
            merge_sha=merge_sha,
            report_id=report_id,
            report_url=report_url,
            history_url=(
                f"{bot_config.archive_base_url}/{repository_path}{number}/"
                if report_url and bot_config.archive_base_url
                else None
            ),
            engine_identity=engine_identity,
            review_fingerprint=review_fingerprint,
        )
    )
    # Check as close as possible to publication, after paginating old comments.
    if (
        expected_context is not None
        and pull_request_context(bot_config, token, number)["base_ref"]
        != expected_context["base_ref"]
    ):
        return "stale"
    if current_head(bot_config, number) != head_sha:
        return "stale"
    if not is_current():
        return "stale"

    def dispatch(method, path, intended_body):
        response = forgejo_request(
            bot_config, token, path, method, {"body": intended_body}
        )
        if method == "POST" and response.get("user", {}).get("login") != bot_login:
            raise ValueError("Forgejo token does not belong to bot account")
        return response

    return delivery.execute(
        "POST" if comment is None else "PATCH",
        f"/issues/{number}/comments"
        if comment is None
        else f"/issues/comments/{comment['id']}",
        body,
        comment,
        dispatch,
        is_current,
    )
