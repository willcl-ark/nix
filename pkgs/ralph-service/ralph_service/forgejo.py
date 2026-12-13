"""Forgejo API access, public discussion reads, and review comments."""

from datetime import datetime, timezone
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

from ralph.repository import MAX_TOOL_BYTES
from ralph.evidence import ToolFailure
from ralph.research import add_source
from . import config
from .github import MARKER_PREFIX
from .repository import current_head

MAX_DISCUSSION_RESPONSE_BYTES = 500_000
MAX_COMMENT_PAGES = 1000
DISCUSSION_PAGE_LIMIT = 10


def _retrieved_at():
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _parse_time(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


def _visible_before_cutoff(record, cutoff):
    if cutoff is None:
        return True
    cutoff_time = _parse_time(cutoff)
    if cutoff_time is None or not isinstance(record, dict):
        return False
    timestamps = [
        _parse_time(record.get(field))
        for field in ("created_at", "updated_at", "submitted_at")
        if record.get(field)
    ]
    if not timestamps:
        return False
    return all(moment is not None and moment <= cutoff_time for moment in timestamps)


def _discussion_title_body(issue, cutoff, body_limit):
    if _visible_before_cutoff(issue, cutoff):
        title = str(issue.get("title") or "")[:300]
        raw_body = str(issue.get("body") or "")
        body = raw_body[:body_limit]
        if len(raw_body) > body_limit:
            body += "\n[Description truncated]"
        return title, body
    return (
        "[title unavailable before cutoff]",
        "Description unavailable because current metadata is after the cutoff or incomplete.",
    )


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


def public_discussion_request(bot_config, path):
    """Read only discussion data available without credentials."""
    url = urllib.parse.urlsplit(f"{bot_config.forgejo_api}{path}")
    headers = {"Accept": "application/json", "User-Agent": "ralph/1.0"}
    if url.hostname == "api.github.com":
        query = urllib.parse.parse_qsl(url.query, keep_blank_values=True)
        url = url._replace(
            query=urllib.parse.urlencode(
                [("per_page" if key == "limit" else key, value) for key, value in query]
            )
        )
        if token := os.environ.get("GITHUB_TOKEN"):
            headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url.geturl(), headers=headers)
    with urllib.request.urlopen(request, timeout=30) as response:
        content = response.read(MAX_DISCUSSION_RESPONSE_BYTES + 1)
    if len(content) > MAX_DISCUSSION_RESPONSE_BYTES:
        raise ValueError("Public discussion response exceeds context limit")
    return json.loads(content)


def pull_request_url(bot_config, number):
    return config.pull_request_url(bot_config.repository_url, number)


def _discussion_url(bot_config, kind, number):
    if kind == "PR":
        return pull_request_url(bot_config, number)
    return f"{bot_config.repository_url}/issues/{number}"


def search_discussions(bot_config, query, current_pr, cutoff=None):
    if (
        not isinstance(query, str)
        or not 3 <= len(query) <= 100
        or any(char in query for char in "\r\n\x00")
    ):
        raise ToolFailure(
            "invalid_request", "Search query must be 3 to 100 characters on one line."
        )
    path = "/issues?state=all&limit=10&q=" + urllib.parse.quote(query)
    try:
        issues = public_discussion_request(bot_config, path)
    except ValueError:
        raise ToolFailure(
            "unavailable",
            "Public search response is unavailable or exceeds the context limit.",
        )
    if not isinstance(issues, list):
        raise ToolFailure("unavailable", "Forgejo returned invalid search results.")
    result = "Public issue and PR matches in this repository:\n"
    for issue in issues[:10]:
        if (
            not isinstance(issue, dict)
            or not isinstance(issue.get("number"), int)
            or issue["number"] == current_pr
            or not _visible_before_cutoff(issue, cutoff)
        ):
            continue
        kind = "PR" if issue.get("pull_request") else "Issue"
        title = str(issue.get("title") or "").replace("\n", " ")[:200]
        number = issue["number"]
        item = (
            f"{kind} #{number}: {title} ({_discussion_url(bot_config, kind, number)})\n"
        )
        if len((result + item).encode()) > MAX_TOOL_BYTES:
            return result + "[Results truncated]"
        result += item
    missing = (
        "No matching discussions before cutoff."
        if cutoff
        else "No matching discussions."
    )
    return result if len(result.splitlines()) > 1 else missing


def read_discussion(
    bot_config, number, current_pr, cutoff=None, *, sources=None, notices=None
):
    if (
        not isinstance(number, int)
        or isinstance(number, bool)
        or not 1 <= number <= 10_000_000
    ):
        raise ToolFailure("invalid_request", "Invalid issue or PR number.")
    if number == current_pr:
        raise ToolFailure(
            "invalid_request",
            "The current PR's discussion is excluded from this review.",
        )
    try:
        issue = public_discussion_request(bot_config, f"/issues/{number}")
    except ValueError:
        raise ToolFailure(
            "unavailable",
            "Public discussion is unavailable or exceeds the context limit.",
        )
    if not isinstance(issue, dict) or issue.get("number") != number:
        raise ToolFailure("unavailable", "Forgejo returned an invalid discussion.")
    kind = "PR" if issue.get("pull_request") else "Issue"
    title, body = _discussion_title_body(issue, cutoff, 3000)
    result = (
        f"{kind} #{number}: {title}\n"
        f"{_discussion_url(bot_config, kind, number)}\n"
        f"{'Cutoff' if cutoff else 'Retrieved at'}: {cutoff or _retrieved_at()}\n"
        f"Description:\n{body}\n"
    )
    if len(result.encode()) > MAX_TOOL_BYTES:
        marker = "\n[Description truncated]"
        result = (
            result.encode()[: MAX_TOOL_BYTES - len(marker)].decode(errors="ignore")
            + marker
        )
        if notices is not None:
            notices.append(
                "Description truncated by the tool byte limit; comments not read."
            )
        if _visible_before_cutoff(issue, cutoff) and (
            issue.get("title") or issue.get("body")
        ):
            add_source(
                sources,
                _discussion_url(bot_config, kind, number),
                "description",
                result,
            )
        return result
    if _visible_before_cutoff(issue, cutoff) and (
        issue.get("title") or issue.get("body")
    ):
        add_source(
            sources, _discussion_url(bot_config, kind, number), "description", result
        )
    try:
        comments = public_discussion_request(
            bot_config, f"/issues/{number}/comments?limit=20&page=1"
        )
    except ValueError:
        raise ToolFailure(
            "unavailable", result + "Comments exceed the public context response limit."
        )
    if not isinstance(comments, list):
        if notices is not None:
            notices.append("Forgejo returned invalid comments.")
        return result + "Forgejo returned invalid comments."
    human = [
        comment
        for comment in comments
        if isinstance(comment, dict) and not _is_bot_comment(comment, bot_config)
    ]
    visible = [comment for comment in human if _visible_before_cutoff(comment, cutoff)]
    selected = visible[:2] + visible[-6:] if len(visible) > 8 else visible
    suffix = " before cutoff" if cutoff else ""
    result += f"Selected comments ({len(selected)} of {len(human)}{suffix}):\n"
    omitted = len(human) - len(visible)
    if omitted:
        if notices is not None:
            notices.append(
                f"{omitted} comments omitted by cutoff or incomplete metadata."
            )
        result += f"{omitted} comments were omitted because current metadata is after the cutoff or incomplete.\n"
    seen = set()
    for comment in selected:
        if comment.get("id") in seen:
            continue
        seen.add(comment.get("id"))
        author = (
            (comment.get("user") or {}).get("login")
            or comment.get("original_author")
            or "unknown"
        )
        raw_content = str(comment.get("body") or "")
        if notices is not None and len(raw_content) > 1000:
            notices.append(f"Comment {comment.get('id')} truncated.")
        content = raw_content[:1000]
        item = f"{author}: {content}\n"
        if len((result + item).encode()) > MAX_TOOL_BYTES:
            if notices is not None:
                notices.append("Comments truncated by the tool byte limit.")
            return result + "[Comments truncated]"
        result += item
        add_source(sources, comment.get("html_url"), "comment", item)
    return result


def _comment_author(comment):
    return (
        (comment.get("user") or {}).get("login")
        or comment.get("original_author")
        or "unknown"
    )


def _is_bot_comment(comment, bot_config):
    body = str(comment.get("body") or comment.get("content") or "")
    user = comment.get("user") if isinstance(comment.get("user"), dict) else {}
    login = str(user.get("login") or "")
    kind = str(user.get("type") or "")
    return (
        bot_config.comment_marker in body
        or MARKER_PREFIX in body
        or kind.lower() == "bot"
        or login.endswith("[bot]")
    )


def _append_comments(
    result,
    comments,
    bot_config,
    *,
    limit=DISCUSSION_PAGE_LIMIT,
    cutoff=None,
    sources=None,
    notices=None,
):
    if not isinstance(comments, list):
        if notices is not None:
            notices.append("Comments are unavailable.")
        return result + "Comments are unavailable.\n"
    human = [
        comment
        for comment in comments
        if isinstance(comment, dict) and not _is_bot_comment(comment, bot_config)
    ]
    visible = [comment for comment in human if _visible_before_cutoff(comment, cutoff)]
    selected = visible[:limit]
    suffix = " before cutoff" if cutoff else ""
    result += (
        f"Comments on this page ({len(selected)} of {len(human)} non-bot{suffix}):\n"
    )
    omitted = len(human) - len(visible)
    if omitted:
        if notices is not None:
            notices.append(
                f"{omitted} comments omitted by cutoff or incomplete metadata."
            )
        result += f"{omitted} comments were omitted because current metadata is after the cutoff or incomplete.\n"
    seen = set()
    urls = []
    for comment in selected:
        if comment.get("id") in seen:
            continue
        seen.add(comment.get("id"))
        author = _comment_author(comment)
        identifier = comment.get("id")
        identifier_text = f" id={identifier}" if identifier is not None else ""
        body = str(comment.get("body") or comment.get("content") or "")
        if notices is not None and len(body) > 1500:
            notices.append(f"Comment {identifier} truncated.")
        content = body[:1500] + ("\n[Comment truncated]" if len(body) > 1500 else "")
        url = (
            comment.get("html_url")
            or comment.get("pull_request_url")
            or f"{bot_config.repository_url}/pulls"
        )
        item = f"{author}{identifier_text} ({url}): {content}\n"
        prefix = "Fetched comment URLs: " + json.dumps([*urls, url]) + "\n"
        if len((prefix + result + item).encode()) > MAX_TOOL_BYTES:
            if notices is not None:
                notices.append("Comments truncated by the tool byte limit.")
            result += "[Comments truncated]\n"
            break
        result += item
        urls.append(url)
        add_source(sources, comment.get("html_url"), "comment", item)
    return "Fetched comment URLs: " + json.dumps(urls) + "\n" + result


def _public_discussion_page(
    bot_config, path, *, page, limit=DISCUSSION_PAGE_LIMIT, cutoff=None
):
    separator = "&" if "?" in path else "?"
    try:
        items = public_discussion_request(
            bot_config, f"{path}{separator}limit={limit}&page={page}"
        )
    except (ValueError, urllib.error.HTTPError, urllib.error.URLError, TimeoutError):
        return None, True
    if not isinstance(items, list):
        return None, True
    return items, len(items) == limit


def _slice_page(items, page, limit=DISCUSSION_PAGE_LIMIT, cutoff=None):
    start = (page - 1) * limit
    selected = items[start : start + limit]
    return selected, len(items) > start + limit


def read_current_pr_discussion(
    bot_config,
    number,
    kind="comments",
    page=1,
    review_id=0,
    cutoff=None,
    *,
    sources=None,
    notices=None,
):
    if (
        not isinstance(number, int)
        or isinstance(number, bool)
        or not 1 <= number <= 10_000_000
    ):
        raise ToolFailure("invalid_request", "Invalid pull request number.")
    if (
        not isinstance(page, int)
        or isinstance(page, bool)
        or not 1 <= page <= MAX_COMMENT_PAGES
    ):
        raise ToolFailure("invalid_request", f"Page must be 1 to {MAX_COMMENT_PAGES}.")
    if kind not in {"comments", "inline", "reviews"}:
        raise ToolFailure(
            "invalid_request", "Kind must be comments, inline, or reviews."
        )
    if not isinstance(review_id, int) or isinstance(review_id, bool) or review_id < 0:
        raise ToolFailure("invalid_request", "review_id must be a nonnegative integer.")
    if kind == "inline" and review_id < 1:
        raise ToolFailure(
            "invalid_request",
            "Use kind=reviews first, then pass a positive review_id for inline comments.",
        )
    try:
        issue = public_discussion_request(bot_config, f"/issues/{number}")
    except ValueError:
        raise ToolFailure(
            "unavailable",
            "Current PR discussion is unavailable or exceeds the context limit.",
        )
    if not isinstance(issue, dict) or issue.get("number") != number:
        raise ToolFailure(
            "unavailable", "Forgejo returned an invalid current PR discussion."
        )
    title, body = _discussion_title_body(issue, cutoff, 4000)
    result = (
        f"Current PR #{number}: {title}\n"
        f"{pull_request_url(bot_config, number)}\n"
        f"{'Cutoff' if cutoff else 'Retrieved at'}: {cutoff or _retrieved_at()}\n"
        f"Description:\n{body}\n"
    )
    if len(result.encode()) > MAX_TOOL_BYTES:
        marker = "\n[Description truncated]\n"
        result = (
            result.encode()[: MAX_TOOL_BYTES - len(marker)].decode(errors="ignore")
            + marker
        )
        if notices is not None:
            notices.append(
                "Description truncated by the tool byte limit; comments not read."
            )
        if _visible_before_cutoff(issue, cutoff) and (
            issue.get("title") or issue.get("body")
        ):
            add_source(
                sources, pull_request_url(bot_config, number), "description", result
            )
        return result
    if _visible_before_cutoff(issue, cutoff) and (
        issue.get("title") or issue.get("body")
    ):
        add_source(sources, pull_request_url(bot_config, number), "description", result)
    if kind == "comments":
        comments, truncated = _public_discussion_page(
            bot_config, f"/issues/{number}/comments", page=page, cutoff=cutoff
        )
        result += f"Issue comments page {page}:\n"
        result = _append_comments(
            result,
            comments,
            bot_config,
            cutoff=cutoff,
            sources=sources,
            notices=notices,
        )
    elif kind == "inline":
        truncated = True
        try:
            comments = public_discussion_request(
                bot_config, f"/pulls/{number}/reviews/{review_id}/comments"
            )
        except (
            ValueError,
            urllib.error.HTTPError,
            urllib.error.URLError,
            TimeoutError,
        ):
            comments = None
            truncated = True
        if isinstance(comments, list):
            comments, truncated = _slice_page(comments, page, cutoff=cutoff)
        result += f"Inline review comments for review {review_id}, page {page}:\n"
        result = _append_comments(
            result,
            comments,
            bot_config,
            cutoff=cutoff,
            sources=sources,
            notices=notices,
        )
    else:
        reviews, truncated = _public_discussion_page(
            bot_config, f"/pulls/{number}/reviews", page=page, cutoff=cutoff
        )
        result += f"Pull review summaries page {page}:\n"
        result = _append_comments(
            result, reviews, bot_config, cutoff=cutoff, sources=sources, notices=notices
        )
    if truncated:
        if notices is not None:
            notices.append(f"{kind} may continue on page {page + 1}.")
        result += f"{kind} may continue on page {page + 1}.\n"
    return result


def _github_api(path, token=None):
    request = urllib.request.Request(
        "https://api.github.com" + path,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "ralph/1.0",
            **({"Authorization": f"Bearer {token}"} if token else {}),
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        content = response.read(MAX_DISCUSSION_RESPONSE_BYTES + 1)
    if len(content) > MAX_DISCUSSION_RESPONSE_BYTES:
        raise ValueError("GitHub response exceeds context limit")
    return json.loads(content)


def _parse_github_issue_url(url):
    if not isinstance(url, str) or not url.startswith("https://github.com/"):
        return None
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.netloc != "github.com":
        return None
    path = [part for part in parts.path.split("/") if part]
    if len(path) < 4 or path[2] not in {"pull", "pulls", "issues"}:
        return None
    try:
        number = int(path[3])
    except ValueError:
        return None
    owner, repo = path[0], path[1]
    if not owner.replace("-", "").replace("_", "").isalnum():
        return None
    if not repo.replace("-", "").replace("_", "").replace(".", "").isalnum():
        return None
    return owner, repo, number


def _github_page(
    path, *, page, per_page=DISCUSSION_PAGE_LIMIT, cutoff=None, token=None
):
    separator = "&" if "?" in path else "?"
    try:
        items = _github_api(f"{path}{separator}per_page={per_page}&page={page}", token)
    except (ValueError, urllib.error.HTTPError, urllib.error.URLError, TimeoutError):
        return None, True
    if not isinstance(items, list):
        return None, True
    return items, len(items) == per_page


def _github_fragment_comment(base, fragment, token=None):
    if not isinstance(fragment, str):
        return None, False
    try:
        if fragment.startswith("discussion_r"):
            identifier = int(fragment.removeprefix("discussion_r"))
            return _github_api(f"{base}/pulls/comments/{identifier}", token), True
        if fragment.startswith("issuecomment-"):
            identifier = int(fragment.removeprefix("issuecomment-"))
            return _github_api(f"{base}/issues/comments/{identifier}", token), True
    except (ValueError, urllib.error.HTTPError, urllib.error.URLError, TimeoutError):
        return None, True
    return None, False


def read_github_discussion(
    bot_config,
    url,
    kind="comments",
    page=1,
    cutoff=None,
    token=None,
    *,
    sources=None,
    notices=None,
):
    parsed = _parse_github_issue_url(url)
    if parsed is None:
        raise ToolFailure(
            "invalid_request", "URL must be a public GitHub pull or issue URL."
        )
    if (
        not isinstance(page, int)
        or isinstance(page, bool)
        or not 1 <= page <= MAX_COMMENT_PAGES
    ):
        raise ToolFailure("invalid_request", f"Page must be 1 to {MAX_COMMENT_PAGES}.")
    if kind not in {"comments", "inline", "reviews"}:
        raise ToolFailure(
            "invalid_request", "Kind must be comments, inline, or reviews."
        )
    owner, repo, number = parsed
    base = f"/repos/{owner}/{repo}"
    fragment = urllib.parse.urlsplit(url).fragment
    try:
        issue = _github_api(f"{base}/issues/{number}", token)
    except (ValueError, urllib.error.HTTPError, urllib.error.URLError, TimeoutError):
        raise ToolFailure(
            "unavailable",
            "GitHub discussion is unavailable or exceeds the context limit.",
        )
    if not isinstance(issue, dict):
        issue = {}
    issue.setdefault("number", number)
    title, body = _discussion_title_body(issue, cutoff, 4000)
    result = (
        f"GitHub discussion {owner}/{repo} #{number}: {title}\n"
        f"https://github.com/{owner}/{repo}/pull/{number}\n"
        f"{'Cutoff' if cutoff else 'Retrieved at'}: {cutoff or _retrieved_at()}\n"
        f"Description:\n{body}\n"
    )
    if _visible_before_cutoff(issue, cutoff) and (
        issue.get("title") or issue.get("body")
    ):
        add_source(
            sources,
            f"https://github.com/{owner}/{repo}/pull/{number}",
            "description",
            result,
        )
    fragment_comment, had_fragment = _github_fragment_comment(base, fragment, token)
    if had_fragment:
        result += "GitHub referenced comment:\n"
        result = _append_comments(
            result,
            [fragment_comment] if isinstance(fragment_comment, dict) else None,
            bot_config,
            cutoff=cutoff,
            sources=sources,
            notices=notices,
        )
        return result
    if kind == "comments":
        comments, truncated = _github_page(
            f"{base}/issues/{number}/comments", page=page, cutoff=cutoff, token=token
        )
        result += f"GitHub issue comments page {page}:\n"
    elif kind == "inline":
        comments, truncated = _github_page(
            f"{base}/pulls/{number}/comments", page=page, cutoff=cutoff, token=token
        )
        result += f"GitHub inline review comments page {page}:\n"
    else:
        comments, truncated = _github_page(
            f"{base}/pulls/{number}/reviews", page=page, cutoff=cutoff, token=token
        )
        result += f"GitHub review summaries page {page}:\n"
    result = _append_comments(
        result, comments, bot_config, cutoff=cutoff, sources=sources, notices=notices
    )
    if truncated:
        if notices is not None:
            notices.append(f"GitHub {kind} may continue on page {page + 1}.")
        result += f"GitHub {kind} may continue on page {page + 1}.\n"
    return result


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
    source_base_sha,
    report_url=None,
    history_url=None,
    engine_identity=None,
    review_fingerprint=None,
):
    # Public commit-pinned pages on the Forgejo mirror are scraper bait, so
    # code links point at the upstream GitHub repository when there is one.
    if bot_config.github_repository:
        code_url = f"https://github.com/{bot_config.github_repository}"
        tree = "blob"
    else:
        code_url = bot_config.repository_url.rstrip("/")
        tree = "src/commit"

    def location_link(match):
        path, line, side = match.groups()
        revision = source_base_sha if side == "base" else head_sha
        url = (
            f"{code_url}/{tree}/{revision}/{urllib.parse.quote(path, safe='/')}#L{line}"
        )
        return f"Location: [`{path}:{line}`](<{url}>) ({side})."

    content = re.sub(
        r"^Location: `?([^`\n]+):(\d+)`? \((base|head)\)\.$",
        location_link,
        content.strip(),
        flags=re.MULTILINE,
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
        f"{case_marker}\n{content}\n\n---\n\n"
        f"Reviewed: [`{head_sha[:12]}`](<{code_url}/commit/{head_sha}>)"
        f"{report_link}\n{permalink}"
    )


def comment_matches_head(comment, head_sha):
    return (
        comment is not None
        and f"<!-- ralph-head:{head_sha} -->"
        in comment.get("body", "").splitlines()[:5]
    )


def comment_matches_engine(
    comment, base_sha, head_sha, engine_identity, review_fingerprint=None
):
    if comment is None:
        return False
    expected = engine_marker(engine_identity)
    lines = [line.strip() for line in comment.get("body", "").splitlines()[:5]]
    return (
        expected in lines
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
    source_base_sha,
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
    repository_path = "" if bot_config.repo_id == "core" else f"{bot_config.repo_id}/"
    body = delivery.body(
        lambda: review_body(
            bot_config,
            base_sha,
            head_sha,
            content,
            source_base_sha=source_base_sha,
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
