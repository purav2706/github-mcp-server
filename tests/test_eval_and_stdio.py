import json
import sys
from pathlib import Path

import httpx
from mcp import Client, StdioServerParameters

sys.path.insert(0, str(Path(__file__).parents[1] / "evals"))
from run_eval import OpenAICompatibleProvider, fill  # noqa: E402


async def test_server_runs_over_stdio_and_reports_missing_token():
    params = StdioServerParameters(command=sys.executable, args=["-m", "github_mcp.server"], env={"GITHUB_TOKEN": ""})
    async with Client(params) as c:
        names = {t.name for t in (await c.list_tools()).tools}
        r = await c.call_tool("get_my_profile", {})
    assert "count_open_issues" in names and "create_issue" not in names
    assert r.is_error and "GITHUB_TOKEN" in r.content[0].text


async def test_openai_compatible_provider_parses_tool_call():
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["tools"][0]["function"]["name"] == "count_open_issues"
        return httpx.Response(200, json={"choices": [{"message": {"tool_calls": [
            {"function": {"name": "count_open_issues", "arguments": "{\"repos\": [\"a/b\"]}"}}]}}]})

    class T:  # minimal stand-in for an MCP Tool
        name, description, input_schema = "count_open_issues", "Count", {"type": "object"}

    p = OpenAICompatibleProvider("http://x/v1", "m", None)
    p.http = httpx.AsyncClient(base_url="http://x/v1", transport=httpx.MockTransport(handler))
    assert await p.choose({"text": "how many?"}, [T()], "sys") == ("count_open_issues", {"repos": ["a/b"]})


def test_fill_placeholders():
    ctx = {"repo": "me/app", "owner": "me", "issue": 7}
    assert fill({"repo": "{repo}", "issue_number": "{issue}", "q": "#{issue} in {repo}"}, ctx) == {
        "repo": "me/app", "issue_number": 7, "q": "#7 in me/app"}
