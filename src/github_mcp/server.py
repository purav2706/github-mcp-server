"""GitHub MCP server.

Run it with `github-mcp-server` (stdio). An MCP client (Claude Desktop, Claude Code,
Cursor, the eval harness in /evals ...) launches this process and talks to it over
stdin/stdout. The client's model reads the tool *names and descriptions* below and
decides on its own which one to call. That is why the descriptions say when to use
each tool, and when to use a different one instead.
"""

from __future__ import annotations

import logging
import os
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from .confirmations import ConfirmationStore, confirmation_required
from .github_client import GitHubClient, GitHubError

log = logging.getLogger(__name__)

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)
# Writes are additive (create/label/comment), never destructive. There are no delete tools.
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True)

INSTRUCTIONS = """\
Tools for the authenticated user's GitHub account.
- Repo arguments accept 'owner/name' or just 'name' for the user's own repos.
- Prefer the most specific tool: counting open issues -> count_open_issues; listing issues in one repo -> list_issues; keyword search -> search_issues.
- Write tools never act on the first call. They return a preview and a confirmation_token. Show the preview to the user and only call again with the token after the user explicitly agrees.
- There are no delete tools. If asked to delete something, say it is not supported.
"""

RepoArg = Annotated[str, Field(description="Repository as 'owner/name', or just 'name' for one of your own repos.")]
Limit = Annotated[int, Field(ge=1, le=100, description="Maximum number of items to return (1-100).")]
TokenArg = Annotated[
    str | None,
    Field(description="Leave empty on the first call. Pass the token from the preview only after the user confirmed."),
]


def _issue_summary(issue: dict[str, Any]) -> dict[str, Any]:
    return {
        "number": issue["number"],
        "title": issue["title"],
        "state": issue["state"],
        "labels": [lbl["name"] for lbl in issue.get("labels", [])],
        "assignees": [a["login"] for a in issue.get("assignees") or []],
        "comments": issue.get("comments", 0),
        "created_at": issue.get("created_at"),
        "url": issue.get("html_url"),
    }


def build_server(gh: GitHubClient, *, enable_writes: bool = False) -> MCPServer:
    mcp = MCPServer(name="github", instructions=INSTRUCTIONS, version="0.1.0")
    confirmations = ConfirmationStore()

    async def call(coro):
        """Turn anticipated GitHub failures into clean tool errors the model can read."""
        try:
            return await coro
        except GitHubError as exc:
            raise ToolError(str(exc)) from exc

    # ================================================================ READ TOOLS

    @mcp.tool(annotations=READ_ONLY)
    async def get_my_profile() -> dict[str, Any]:
        """Get the authenticated GitHub user's profile: login, name, public/private repo counts, followers.

        Use for "who am I on GitHub" or "how many repos do I have" style questions.
        """

        async def run():
            u = await gh.get_json("/user")
            return {
                "login": u["login"],
                "name": u.get("name"),
                "public_repos": u.get("public_repos"),
                "private_repos": u.get("total_private_repos"),
                "followers": u.get("followers"),
                "following": u.get("following"),
                "created_at": u.get("created_at"),
                "url": u.get("html_url"),
            }

        return await call(run())

    @mcp.tool(annotations=READ_ONLY)
    async def list_my_repos(
        sort: Literal["pushed", "updated", "created", "full_name"] = "pushed",
        visibility: Literal["all", "public", "private"] = "all",
        include_forks: bool = True,
        limit: Limit = 30,
    ) -> dict[str, Any]:
        """List repositories owned by the authenticated user, with language, stars and visibility.

        Use to see which repos exist, find a repo's exact name, or answer "what did I work on
        recently" (sort='pushed'). Do NOT use this to count issues: use count_open_issues.
        """

        async def run():
            repos = await gh.paginate(
                "/user/repos", {"affiliation": "owner", "sort": sort, "visibility": visibility}, limit=limit
            )
            if not include_forks:
                repos = [r for r in repos if not r.get("fork")]
            return {
                "count": len(repos),
                "repos": [
                    {
                        "full_name": r["full_name"],
                        "private": r["private"],
                        "fork": r.get("fork", False),
                        "language": r.get("language"),
                        "stars": r.get("stargazers_count", 0),
                        "pushed_at": r.get("pushed_at"),
                        "description": r.get("description"),
                    }
                    for r in repos
                ],
            }

        return await call(run())

    @mcp.tool(annotations=READ_ONLY)
    async def get_repo_details(repo: RepoArg) -> dict[str, Any]:
        """Get details of ONE repository: description, default branch, language, stars, forks, topics, license, dates.

        Use when the question is about a single repo's metadata. For its issues use list_issues,
        for its pull requests use list_pull_requests.
        """

        async def run():
            full = await gh.resolve_repo(repo)
            r = await gh.get_json(f"/repos/{full}")
            return {
                "full_name": r["full_name"],
                "description": r.get("description"),
                "private": r["private"],
                "default_branch": r.get("default_branch"),
                "language": r.get("language"),
                "stars": r.get("stargazers_count"),
                "forks": r.get("forks_count"),
                "watchers": r.get("subscribers_count"),
                "topics": r.get("topics", []),
                "license": (r.get("license") or {}).get("spdx_id"),
                "archived": r.get("archived"),
                "created_at": r.get("created_at"),
                "pushed_at": r.get("pushed_at"),
                "url": r.get("html_url"),
            }

        return await call(run())

    @mcp.tool(annotations=READ_ONLY)
    async def count_open_issues(
        repos: Annotated[
            list[str] | None,
            Field(description="Optional list of repos to restrict the count to. Omit to count across ALL your repos."),
        ] = None,
    ) -> dict[str, Any]:
        """Count OPEN issues (pull requests excluded) across all of your repositories, with a per-repo breakdown.

        Use for "how many open issues do I have", "which repo has the most open issues".
        Returns numbers, not issue details; to see the actual issues in a repo use list_issues.
        """

        async def run():
            if repos:
                scope = " ".join([f"repo:{await gh.resolve_repo(r)}" for r in repos])
            else:
                scope = f"user:{await gh.login()}"
            q = f"is:issue is:open {scope}"
            first = await gh.get_json("/search/issues", {"q": q, "per_page": 1})
            total = first["total_count"]
            # Per-repo breakdown (search API caps results at 1000 items).
            items = await gh.paginate("/search/issues", {"q": q}, limit=min(total, 1000)) if total else []
            per_repo: dict[str, int] = {}
            for it in items:
                name = it["repository_url"].split("/repos/", 1)[1]
                per_repo[name] = per_repo.get(name, 0) + 1
            breakdown = sorted(per_repo.items(), key=lambda kv: -kv[1])
            return {
                "total_open_issues": total,
                "repos_with_open_issues": len(per_repo),
                "per_repo": [{"repo": k, "open_issues": v} for k, v in breakdown],
                "breakdown_complete": total <= 1000 and not first.get("incomplete_results", False),
            }

        return await call(run())

    @mcp.tool(annotations=READ_ONLY)
    async def list_issues(
        repo: RepoArg,
        state: Literal["open", "closed", "all"] = "open",
        labels: Annotated[list[str] | None, Field(description="Only issues that have ALL of these labels.")] = None,
        assignee: Annotated[str | None, Field(description="GitHub login, or '*' for any, 'none' for unassigned.")] = None,
        limit: Limit = 30,
    ) -> dict[str, Any]:
        """List issues in ONE repository, optionally filtered by state, labels or assignee. Pull requests are excluded.

        Use when the user names a repo and wants to see its issues (e.g. "show open bugs in my-app").
        For a total across all repos use count_open_issues; for keyword search use search_issues.
        """

        async def run():
            full = await gh.resolve_repo(repo)
            params: dict[str, Any] = {"state": state}
            if labels:
                params["labels"] = ",".join(labels)
            if assignee:
                params["assignee"] = assignee
            # GitHub's issues endpoint also returns PRs; over-fetch and filter them out.
            raw = await gh.paginate(f"/repos/{full}/issues", params, limit=min(limit * 2, 200))
            issues = [i for i in raw if "pull_request" not in i][:limit]
            return {"repo": full, "state": state, "count": len(issues), "issues": [_issue_summary(i) for i in issues]}

        return await call(run())

    @mcp.tool(annotations=READ_ONLY)
    async def get_issue(
        repo: RepoArg,
        issue_number: Annotated[int, Field(ge=1, description="The issue number, e.g. 42.")],
    ) -> dict[str, Any]:
        """Get ONE issue in full: its body text, labels, assignees and the latest comments.

        Use when the user refers to a specific issue number ("what is issue #12 in my-app about?").
        """

        async def run():
            full = await gh.resolve_repo(repo)
            issue = await gh.get_json(f"/repos/{full}/issues/{issue_number}")
            if "pull_request" in issue:
                raise GitHubError(f"#{issue_number} in {full} is a pull request, not an issue. Use list_pull_requests.")
            comments = []
            if issue.get("comments"):
                comments = await gh.get_json(f"/repos/{full}/issues/{issue_number}/comments", {"per_page": 100})
            body = issue.get("body") or ""
            return {
                **_issue_summary(issue),
                "repo": full,
                "author": issue["user"]["login"],
                "body": body[:4000] + ("... [truncated]" if len(body) > 4000 else ""),
                "latest_comments": [
                    {"author": c["user"]["login"], "created_at": c["created_at"], "body": c["body"][:1000]}
                    for c in comments[-5:]
                ],
            }

        return await call(run())

    @mcp.tool(annotations=READ_ONLY)
    async def search_issues(
        query: Annotated[str, Field(min_length=1, description="Keywords to look for in issue titles and bodies.")],
        only_my_repos: Annotated[bool, Field(description="True: search only your repos. False: all of GitHub.")] = True,
        state: Literal["open", "closed", "all"] = "open",
        limit: Limit = 20,
    ) -> dict[str, Any]:
        """Full-text KEYWORD search over issues (titles and bodies), by default only in your repos.

        Use when the user is looking for issues about a topic ("any issues mentioning login timeout?")
        and does not name a single repo. Not for counting: use count_open_issues.
        """

        async def run():
            q = f"{query} is:issue"
            if state != "all":
                q += f" is:{state}"
            if only_my_repos:
                q += f" user:{await gh.login()}"
            data = await gh.get_json("/search/issues", {"q": q, "per_page": limit})
            return {
                "query": q,
                "total_matches": data["total_count"],
                "issues": [
                    {"repo": i["repository_url"].split("/repos/", 1)[1], **_issue_summary(i)}
                    for i in data["items"][:limit]
                ],
            }

        return await call(run())

    @mcp.tool(annotations=READ_ONLY)
    async def list_pull_requests(
        repo: RepoArg,
        state: Literal["open", "closed", "all"] = "open",
        limit: Limit = 30,
    ) -> dict[str, Any]:
        """List pull requests (PRs) in ONE repository with author, branches and draft status.

        Use for anything about PRs / merge requests. Issues are a different thing: use list_issues.
        """

        async def run():
            full = await gh.resolve_repo(repo)
            prs = await gh.paginate(f"/repos/{full}/pulls", {"state": state}, limit=limit)
            return {
                "repo": full,
                "state": state,
                "count": len(prs),
                "pull_requests": [
                    {
                        "number": p["number"],
                        "title": p["title"],
                        "author": p["user"]["login"],
                        "draft": p.get("draft", False),
                        "head": p["head"]["ref"],
                        "base": p["base"]["ref"],
                        "created_at": p.get("created_at"),
                        "merged_at": p.get("merged_at"),
                        "url": p.get("html_url"),
                    }
                    for p in prs
                ],
            }

        return await call(run())

    @mcp.tool(annotations=READ_ONLY)
    async def list_labels(repo: RepoArg) -> dict[str, Any]:
        """List the labels defined in ONE repository (name, color, description).

        Use to see which labels exist before suggesting or adding labels.
        """

        async def run():
            full = await gh.resolve_repo(repo)
            labels = await gh.paginate(f"/repos/{full}/labels", limit=100)
            return {
                "repo": full,
                "labels": [{"name": l["name"], "color": l["color"], "description": l.get("description")} for l in labels],
            }

        return await call(run())

    # ================================================================ WRITE TOOLS
    # Only registered when GITHUB_MCP_ENABLE_WRITES=true. Each one is two-step:
    # first call = preview + token (nothing written), second call with token = do it.

    if not enable_writes:
        return mcp

    @mcp.tool(annotations=WRITE)
    async def create_issue(
        repo: RepoArg,
        title: Annotated[str, Field(min_length=1, max_length=256)],
        body: str = "",
        labels: list[str] | None = None,
        confirmation_token: TokenArg = None,
    ) -> dict[str, Any]:
        """Create a NEW issue in a repository. Requires user confirmation (two steps).

        First call without confirmation_token: returns a preview, creates nothing.
        After the user explicitly approves, call again with identical arguments + confirmation_token.
        """

        async def run():
            full = await gh.resolve_repo(repo)
            args = {"repo": full, "title": title, "body": body, "labels": sorted(labels or [])}
            if not confirmation_token:
                return confirmation_required(f"Create issue in {full}", args, confirmations.issue("create_issue", args))
            if problem := confirmations.consume(confirmation_token, "create_issue", args):
                raise GitHubError(problem)
            payload: dict[str, Any] = {"title": title, "body": body}
            if labels:
                payload["labels"] = labels
            issue = (await gh.request("POST", f"/repos/{full}/issues", json=payload)).json()
            return {"status": "created", "number": issue["number"], "url": issue["html_url"]}

        return await call(run())

    @mcp.tool(annotations=WRITE)
    async def add_labels_to_issue(
        repo: RepoArg,
        issue_number: Annotated[int, Field(ge=1)],
        labels: Annotated[list[str], Field(min_length=1, description="Label names to add. Existing labels are kept.")],
        confirmation_token: TokenArg = None,
    ) -> dict[str, Any]:
        """Add one or more labels to an EXISTING issue or PR. Requires user confirmation (two steps).

        First call without confirmation_token: returns a preview, changes nothing.
        After the user explicitly approves, call again with identical arguments + confirmation_token.
        """

        async def run():
            full = await gh.resolve_repo(repo)
            args = {"repo": full, "issue_number": issue_number, "labels": sorted(labels)}
            if not confirmation_token:
                issue = await gh.get_json(f"/repos/{full}/issues/{issue_number}")
                existing = {l["name"] for l in await gh.paginate(f"/repos/{full}/labels", limit=100)}
                preview = {
                    **args,
                    "issue_title": issue["title"],
                    "current_labels": [l["name"] for l in issue.get("labels", [])],
                    "labels_that_will_be_newly_created_in_repo": sorted(set(labels) - existing),
                }
                token = confirmations.issue("add_labels_to_issue", args)
                return confirmation_required(f"Add labels to {full}#{issue_number}", preview, token)
            if problem := confirmations.consume(confirmation_token, "add_labels_to_issue", args):
                raise GitHubError(problem)
            result = (
                await gh.request("POST", f"/repos/{full}/issues/{issue_number}/labels", json={"labels": labels})
            ).json()
            return {"status": "labels_added", "labels_now": [l["name"] for l in result]}

        return await call(run())

    @mcp.tool(annotations=WRITE)
    async def comment_on_issue(
        repo: RepoArg,
        issue_number: Annotated[int, Field(ge=1)],
        body: Annotated[str, Field(min_length=1)],
        confirmation_token: TokenArg = None,
    ) -> dict[str, Any]:
        """Post a comment on an EXISTING issue or PR. Requires user confirmation (two steps).

        First call without confirmation_token: returns a preview, posts nothing.
        After the user explicitly approves, call again with identical arguments + confirmation_token.
        """

        async def run():
            full = await gh.resolve_repo(repo)
            args = {"repo": full, "issue_number": issue_number, "body": body}
            if not confirmation_token:
                token = confirmations.issue("comment_on_issue", args)
                return confirmation_required(f"Comment on {full}#{issue_number}", args, token)
            if problem := confirmations.consume(confirmation_token, "comment_on_issue", args):
                raise GitHubError(problem)
            c = (
                await gh.request("POST", f"/repos/{full}/issues/{issue_number}/comments", json={"body": body})
            ).json()
            return {"status": "commented", "url": c["html_url"]}

        return await call(run())

    return mcp


def main() -> None:
    logging.basicConfig(level=logging.INFO)  # stdio transport: logs go to stderr, never stdout
    logging.getLogger("httpx").setLevel(logging.WARNING)  # don't log every request URL
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        log.warning("GITHUB_TOKEN is not set; every tool call will return a clear error until it is.")
    writes = os.environ.get("GITHUB_MCP_ENABLE_WRITES", "").lower() in ("1", "true", "yes")
    log.info("Starting GitHub MCP server (writes %s)", "ENABLED (with confirmation)" if writes else "disabled")
    build_server(GitHubClient(token), enable_writes=writes).run("stdio")


if __name__ == "__main__":
    main()
