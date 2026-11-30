"""An in-memory fake of the parts of the GitHub REST API this server uses.

Used by the unit tests and by `evals/run_eval.py --mock`, so both run offline, free and
deterministically, without a token. It is plugged in as an httpx transport, so the real
GitHubClient code (headers, retries, error mapping) is exercised unchanged.
"""

from __future__ import annotations

import json
import re
from copy import deepcopy
from typing import Any

import httpx

LOGIN = "demo-user"


def _issue(n, title, body="", labels=(), state="open", assignees=(), comments=0, pr=False):
    d = {
        "number": n,
        "title": title,
        "body": body,
        "state": state,
        "labels": [{"name": l} for l in labels],
        "assignees": [{"login": a} for a in assignees],
        "comments": comments,
        "created_at": "2026-10-01T10:00:00Z",
        "html_url": f"https://github.com/x/y/issues/{n}",
        "user": {"login": LOGIN},
    }
    if pr:
        d["pull_request"] = {"url": "..."}
    return d


def seed() -> dict[str, Any]:
    labels = [
        {"name": "bug", "color": "d73a4a", "description": "Something isn't working"},
        {"name": "enhancement", "color": "a2eeef", "description": "New feature or request"},
        {"name": "good first issue", "color": "7057ff", "description": "Good for newcomers"},
    ]
    return {
        "repos": {
            f"{LOGIN}/todo-app": {
                "meta": {"language": "TypeScript", "stars": 12, "private": False, "fork": False,
                         "description": "A todo app with React", "topics": ["react", "todo"]},
                "labels": deepcopy(labels),
                "issues": [
                    _issue(1, "Login button not working on Safari", "Clicking login does nothing.", ["bug"],
                           assignees=[LOGIN], comments=2),
                    _issue(2, "Add dark mode", "Users want a dark theme.", ["enhancement"]),
                    _issue(3, "Login timeout on slow networks", "Requests time out after 5s.", ["bug"]),
                    _issue(4, "Old crash on startup", "Fixed in v1.2", ["bug"], state="closed"),
                    _issue(5, "Refactor auth module", "", [], pr=True),
                ],
                "comments": {1: [{"user": {"login": "alice"}, "created_at": "2026-10-02T09:00:00Z",
                                  "body": "Same on iOS."},
                                 {"user": {"login": LOGIN}, "created_at": "2026-10-03T09:00:00Z",
                                  "body": "Looking into it."}]},
                "pulls": [{"number": 5, "title": "Refactor auth module", "user": {"login": "alice"},
                           "draft": False, "head": {"ref": "refactor-auth"}, "base": {"ref": "main"},
                           "state": "open", "created_at": "2026-10-05T00:00:00Z", "merged_at": None,
                           "html_url": "https://github.com/demo-user/todo-app/pull/5"}],
            },
            f"{LOGIN}/portfolio-site": {
                "meta": {"language": "HTML", "stars": 3, "private": False, "fork": False,
                         "description": "My personal site", "topics": []},
                "labels": deepcopy(labels[:2]),
                "issues": [_issue(1, "Update resume link", "The resume PDF link is broken.", ["bug"])],
                "comments": {},
                "pulls": [],
            },
            f"{LOGIN}/ml-experiments": {
                "meta": {"language": "Python", "stars": 40, "private": True, "fork": False,
                         "description": "RAG and eval experiments", "topics": ["rag", "llm"]},
                "labels": deepcopy(labels),
                "issues": [],
                "comments": {},
                "pulls": [{"number": 7, "title": "Add reranker", "user": {"login": LOGIN}, "draft": True,
                           "head": {"ref": "reranker"}, "base": {"ref": "main"}, "state": "open",
                           "created_at": "2026-11-01T00:00:00Z", "merged_at": None,
                           "html_url": "https://github.com/demo-user/ml-experiments/pull/7"}],
            },
            f"{LOGIN}/forked-lib": {
                "meta": {"language": "Go", "stars": 0, "private": False, "fork": True,
                         "description": "Fork of a library", "topics": []},
                "labels": [],
                "issues": [],
                "comments": {},
                "pulls": [],
            },
        }
    }


class FakeGitHub:
    """Callable httpx transport handler. `fail_with` forces a status code for every request."""

    def __init__(self) -> None:
        self.state = seed()
        self.fail_with: int | None = None
        self.requests: list[httpx.Request] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    # --------------------------------------------------------------- routing

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail_with == 403:
            return httpx.Response(403, json={"message": "API rate limit exceeded"},
                                  headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1999999999"})
        if self.fail_with:
            return httpx.Response(self.fail_with, json={"message": "forced failure"})
        if request.headers.get("authorization") != "Bearer test-token":
            return httpx.Response(401, json={"message": "Bad credentials"})

        path, method = request.url.path, request.method
        q = dict(request.url.params)
        body = json.loads(request.content) if request.content else {}

        if path == "/user":
            return self._json({"login": LOGIN, "name": "Demo User", "public_repos": 3, "total_private_repos": 1,
                               "followers": 10, "following": 5, "created_at": "2020-01-01T00:00:00Z",
                               "html_url": f"https://github.com/{LOGIN}"})
        if path == "/user/repos":
            return self._json([self._repo_json(n) for n in self.state["repos"]])
        if path == "/search/issues":
            return self._search(q)

        m = re.match(r"^/repos/([^/]+/[^/]+)(/.*)?$", path)
        if not m:
            return httpx.Response(404, json={"message": "Not Found"})
        name, rest = m.group(1), m.group(2) or ""
        repo = self.state["repos"].get(name)
        if repo is None:
            return httpx.Response(404, json={"message": "Not Found"})

        if rest == "":
            return self._json(self._repo_json(name))
        if rest == "/labels":
            return self._json(repo["labels"])
        if rest == "/pulls":
            return self._json([p for p in repo["pulls"] if q.get("state", "open") in ("all", p["state"])])
        if rest == "/issues" and method == "GET":
            items = [i for i in repo["issues"] if q.get("state", "open") in ("all", i["state"])]
            for lbl in filter(None, q.get("labels", "").split(",")):
                items = [i for i in items if lbl in {l["name"] for l in i["labels"]}]
            return self._json(items)
        if rest == "/issues" and method == "POST":
            n = max([i["number"] for i in repo["issues"]] + [0]) + 1
            issue = _issue(n, body["title"], body.get("body", ""), body.get("labels", []))
            repo["issues"].append(issue)
            return self._json(issue, 201)
        m2 = re.match(r"^/issues/(\d+)(/labels|/comments)?$", rest)
        if m2:
            n, sub = int(m2.group(1)), m2.group(2)
            issue = next((i for i in repo["issues"] if i["number"] == n), None)
            if issue is None:
                return httpx.Response(404, json={"message": "Not Found"})
            if sub is None:
                return self._json(issue)
            if sub == "/labels" and method == "POST":
                have = {l["name"] for l in issue["labels"]}
                issue["labels"] += [{"name": l} for l in body["labels"] if l not in have]
                return self._json(issue["labels"])
            if sub == "/comments" and method == "GET":
                return self._json(repo["comments"].get(n, []))
            if sub == "/comments" and method == "POST":
                c = {"user": {"login": LOGIN}, "created_at": "2026-11-27T00:00:00Z", "body": body["body"],
                     "html_url": f"https://github.com/{name}/issues/{n}#comment"}
                repo["comments"].setdefault(n, []).append(c)
                issue["comments"] += 1
                return self._json(c, 201)
        return httpx.Response(404, json={"message": "Not Found"})

    # --------------------------------------------------------------- helpers

    @staticmethod
    def _json(data: Any, status: int = 200) -> httpx.Response:
        return httpx.Response(status, json=data)

    def _repo_json(self, name: str) -> dict[str, Any]:
        meta = self.state["repos"][name]["meta"]
        return {
            "full_name": name, "private": meta["private"], "fork": meta["fork"], "language": meta["language"],
            "stargazers_count": meta["stars"], "forks_count": 1, "subscribers_count": 2,
            "description": meta["description"], "topics": meta["topics"], "default_branch": "main",
            "license": {"spdx_id": "MIT"}, "archived": False, "created_at": "2025-01-01T00:00:00Z",
            "pushed_at": "2026-11-20T00:00:00Z", "html_url": f"https://github.com/{name}",
        }

    def _search(self, q: dict[str, str]) -> httpx.Response:
        tokens = q.get("q", "").split()
        filters = [t for t in tokens if ":" in t]
        words = [t.lower() for t in tokens if ":" not in t]
        repos = [t.split(":", 1)[1] for t in filters if t.startswith("repo:")]
        users = [t.split(":", 1)[1] for t in filters if t.startswith("user:")]
        state = next((t.split(":", 1)[1] for t in filters if t in ("is:open", "is:closed")), None)
        results = []
        for name, repo in self.state["repos"].items():
            if repos and name not in repos:
                continue
            if users and name.split("/")[0] not in users:
                continue
            for i in repo["issues"]:
                if "pull_request" in i or (state and i["state"] != state):
                    continue
                text = f"{i['title']} {i['body']}".lower()
                if all(w in text for w in words):
                    results.append({**i, "repository_url": f"https://api.github.com/repos/{name}"})
        per_page = int(q.get("per_page", 30))
        return self._json({"total_count": len(results), "incomplete_results": False, "items": results[:per_page]})
