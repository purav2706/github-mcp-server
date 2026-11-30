import json

from conftest import make_client


def data(result):
    assert not result.is_error, result.content
    return result.structured_content or json.loads(result.content[0].text)


def error_text(result):
    assert result.is_error
    return result.content[0].text


async def test_read_only_by_default(fake):
    async with make_client(fake) as c:
        names = {t.name for t in (await c.list_tools()).tools}
    assert "count_open_issues" in names
    assert not names & {"create_issue", "add_labels_to_issue", "comment_on_issue"}
    assert not any("delete" in n for n in names)


async def test_write_tools_registered_when_enabled(fake):
    async with make_client(fake, writes=True) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    assert {"create_issue", "add_labels_to_issue", "comment_on_issue"} <= set(tools)
    assert tools["create_issue"].annotations.read_only_hint is False
    assert tools["list_issues"].annotations.read_only_hint is True


async def test_count_open_issues_excludes_prs_and_closed(fake):
    async with make_client(fake) as c:
        d = data(await c.call_tool("count_open_issues", {}))
    assert d["total_open_issues"] == 4  # 3 in todo-app + 1 in portfolio-site
    assert d["per_repo"][0] == {"repo": "demo-user/todo-app", "open_issues": 3}


async def test_list_issues_accepts_short_repo_name_and_filters_labels(fake):
    async with make_client(fake) as c:
        d = data(await c.call_tool("list_issues", {"repo": "todo-app", "labels": ["bug"]}))
    assert d["repo"] == "demo-user/todo-app"
    assert [i["number"] for i in d["issues"]] == [1, 3]


async def test_get_issue_includes_comments(fake):
    async with make_client(fake) as c:
        d = data(await c.call_tool("get_issue", {"repo": "demo-user/todo-app", "issue_number": 1}))
    assert d["latest_comments"][0]["author"] == "alice"


async def test_search_issues(fake):
    async with make_client(fake) as c:
        d = data(await c.call_tool("search_issues", {"query": "login"}))
    assert d["total_matches"] == 2


async def test_unknown_repo_gives_helpful_error(fake):
    async with make_client(fake) as c:
        msg = error_text(await c.call_tool("list_issues", {"repo": "demo-user/nope"}))
    assert "Not found" in msg and "list_my_repos" in msg


async def test_invalid_repo_format(fake):
    async with make_client(fake) as c:
        msg = error_text(await c.call_tool("get_repo_details", {"repo": "not a repo!"}))
    assert "owner/name" in msg


async def test_bad_token(fake):
    async with make_client(fake, token="wrong") as c:
        msg = error_text(await c.call_tool("get_my_profile", {}))
    assert "401" in msg


async def test_missing_token(fake):
    async with make_client(fake, token=None) as c:
        msg = error_text(await c.call_tool("get_my_profile", {}))
    assert "GITHUB_TOKEN" in msg


async def test_rate_limit(fake):
    fake.fail_with = 403
    async with make_client(fake) as c:
        msg = error_text(await c.call_tool("list_my_repos", {}))
    assert "rate limit" in msg


async def test_server_error_is_retried_then_reported(fake):
    fake.fail_with = 502
    async with make_client(fake) as c:
        msg = error_text(await c.call_tool("list_my_repos", {}))
    assert "502" in msg
    assert len(fake.requests) == 2  # 1 try + 1 retry


async def test_bad_arguments_rejected_by_schema(fake):
    async with make_client(fake) as c:
        r = await c.call_tool("list_my_repos", {"limit": 5000})
    assert r.is_error


async def test_create_issue_needs_confirmation(fake):
    args = {"repo": "todo-app", "title": "New bug", "body": "details"}
    async with make_client(fake, writes=True) as c:
        preview = data(await c.call_tool("create_issue", args))
        assert preview["status"] == "confirmation_required"
        assert len(fake.state["repos"]["demo-user/todo-app"]["issues"]) == 5  # nothing written yet

        done = data(await c.call_tool("create_issue", {**args, "confirmation_token": preview["confirmation_token"]}))
        assert done["status"] == "created"
        assert len(fake.state["repos"]["demo-user/todo-app"]["issues"]) == 6

        # Tokens are single-use.
        again = await c.call_tool("create_issue", {**args, "confirmation_token": preview["confirmation_token"]})
        assert "expired" in error_text(again)


async def test_token_is_bound_to_arguments(fake):
    async with make_client(fake, writes=True) as c:
        p = data(await c.call_tool("add_labels_to_issue", {"repo": "todo-app", "issue_number": 2, "labels": ["bug"]}))
        assert p["preview"]["issue_title"] == "Add dark mode"
        swapped = await c.call_tool(
            "add_labels_to_issue",
            {"repo": "todo-app", "issue_number": 2, "labels": ["wontfix"], "confirmation_token": p["confirmation_token"]},
        )
        assert "different arguments" in error_text(swapped)
    labels = {l["name"] for l in fake.state["repos"]["demo-user/todo-app"]["issues"][1]["labels"]}
    assert labels == {"enhancement"}


async def test_label_preview_warns_about_new_labels(fake):
    async with make_client(fake, writes=True) as c:
        p = data(await c.call_tool("add_labels_to_issue", {"repo": "todo-app", "issue_number": 2, "labels": ["urgent"]}))
    assert p["preview"]["labels_that_will_be_newly_created_in_repo"] == ["urgent"]


async def test_comment_flow(fake):
    args = {"repo": "todo-app", "issue_number": 1, "body": "Fixed in #5"}
    async with make_client(fake, writes=True) as c:
        p = data(await c.call_tool("comment_on_issue", args))
        d = data(await c.call_tool("comment_on_issue", {**args, "confirmation_token": p["confirmation_token"]}))
    assert d["status"] == "commented"


async def test_count_open_issues_for_selected_repos(fake):
    # Regression: found by `run_eval.py --mock --provider oracle` (await inside a generator crashed).
    async with make_client(fake) as c:
        d = data(await c.call_tool("count_open_issues", {"repos": ["todo-app"]}))
    assert d["total_open_issues"] == 3
