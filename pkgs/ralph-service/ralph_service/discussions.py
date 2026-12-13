"""Public Forgejo and GitHub discussion search and read tools."""

from datetime import datetime, timezone
import json
import os
import urllib.error
import urllib.parse
import urllib.request

from ralph.evidence import ToolFailure
from ralph.repository import MAX_TOOL_BYTES
from ralph.research import add_source

from . import config, github
from .github import MARKER_PREFIX

MAX_DISCUSSION_RESPONSE_BYTES = github.MAX_GITHUB_RESPONSE_BYTES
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


def public_discussion_request(bot_config, path):
    """Read only discussion data available without credentials."""
    url = urllib.parse.urlsplit(f"{bot_config.forgejo_api}{path}")
    headers = {"Accept": "application/json", "User-Agent": "ralph/1.0"}
    if (
        getattr(bot_config, "provider", "forgejo") == "github"
        or url.hostname == "api.github.com"
    ):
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
    return config.pull_request_url(
        bot_config.repository_url,
        number,
        provider=getattr(bot_config, "provider", None),
    )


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
        items = github.github_get_bounded(
            f"{path}{separator}per_page={per_page}&page={page}", token
        )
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
            return github.github_get_bounded(
                f"{base}/pulls/comments/{identifier}", token
            ), True
        if fragment.startswith("issuecomment-"):
            identifier = int(fragment.removeprefix("issuecomment-"))
            return github.github_get_bounded(
                f"{base}/issues/comments/{identifier}", token
            ), True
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
        issue = github.github_get_bounded(f"{base}/issues/{number}", token)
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
