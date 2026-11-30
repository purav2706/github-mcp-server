"""Tool-selection eval for the GitHub MCP server.

For each of the 50 questions in questions.json:
  1. Give the model the question + the server's tool list (fetched over MCP, exactly
     like a real client would see it).
  2. Look at the FIRST tool the model decides to call.
  3. If it is an expected tool, actually run it through the MCP server.

Each question ends in one of four outcomes:
  PASS          right tool, and the tool returned a good result
  WRONG_TOOL    model picked another tool / no tool / a tool when none fits
                -> your tool DESCRIPTIONS are unclear
  TOOL_FAILURE  right tool, but the tool crashed or errored unexpectedly
                -> your ERROR HANDLING (or input validation) is weak
  LLM_ERROR     the model call itself failed (not counted against the server)

Safety: write tools only ever get their *first* (preview) call here. The harness strips
any confirmation_token, so an eval run can never create or change anything on GitHub.

Examples:
  python evals/run_eval.py --mock --provider oracle          # offline self-check, no LLM
  python evals/run_eval.py --mock --provider ollama          # free: local model, fake GitHub
  python evals/run_eval.py --provider ollama                 # free: local model, your real GitHub
  python evals/run_eval.py --provider openai --base-url https://api.groq.com/openai/v1 \
      --api-key-env GROQ_API_KEY --model llama-3.3-70b-versatile
  python evals/run_eval.py --provider anthropic              # paid, needs ANTHROPIC_API_KEY
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import httpx
from mcp import Client, StdioServerParameters

HERE = Path(__file__).parent
SYSTEM_PROMPT = (
    "You are an assistant connected to the user's GitHub account through tools. "
    "When a tool can answer the request, call the single most appropriate tool. "
    "If no tool can do what is asked, do not call any tool; explain that instead."
)


# ------------------------------------------------------------------ model providers
# Every provider answers one question: "which tool (and args) would you call first?"


class OracleProvider:
    """Not a model. Always picks the expected tool with example args.

    Use it to check the *server* in isolation: with --provider oracle, any non-PASS
    result is a tool/error-handling bug, never a description problem.
    """

    name = "oracle"

    async def choose(self, question: dict, tools: list, system: str) -> tuple[str | None, dict]:
        return (question["expected"][0] if question["expected"] else None), question["example_args"]


class OpenAICompatibleProvider:
    """Any OpenAI-style /chat/completions endpoint: Ollama (default, free, local), Groq, LM Studio ..."""

    def __init__(self, base_url: str, model: str, api_key: str | None) -> None:
        self.name = f"openai-compatible:{model}"
        self.model = model
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.http = httpx.AsyncClient(base_url=base_url.rstrip("/"), headers=headers, timeout=180)

    async def choose(self, question: dict, tools: list, system: str) -> tuple[str | None, dict]:
        resp = await self.http.post(
            "/chat/completions",
            json={
                "model": self.model,
                "temperature": 0,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": question["text"]}],
                "tools": [
                    {"type": "function",
                     "function": {"name": t.name, "description": t.description or "", "parameters": t.input_schema}}
                    for t in tools
                ],
                "tool_choice": "auto",
            },
        )
        resp.raise_for_status()
        calls = resp.json()["choices"][0]["message"].get("tool_calls") or []
        if not calls:
            return None, {}
        fn = calls[0]["function"]
        args = fn.get("arguments") or "{}"
        return fn["name"], json.loads(args) if isinstance(args, str) else args


class AnthropicProvider:
    """Claude via the official Anthropic SDK (pip install '.[anthropic]'). Costs money."""

    def __init__(self, model: str) -> None:
        import anthropic  # optional dependency

        self.name = f"anthropic:{model}"
        self.model = model
        self.client = anthropic.AsyncAnthropic()  # reads ANTHROPIC_API_KEY

    async def choose(self, question: dict, tools: list, system: str) -> tuple[str | None, dict]:
        response = await self.client.messages.create(
            model=self.model,
            max_tokens=4096,
            system=system,
            tools=[{"name": t.name, "description": t.description or "", "input_schema": t.input_schema} for t in tools],
            messages=[{"role": "user", "content": question["text"]}],
        )
        for block in response.content:
            if block.type == "tool_use":
                return block.name, dict(block.input)
        return None, {}


# ------------------------------------------------------------------ helpers


def fill(value: Any, ctx: dict[str, Any]) -> Any:
    """Replace {repo}/{owner}/{issue} placeholders in strings, lists and dicts."""
    if isinstance(value, str):
        if value == "{issue}":
            return ctx["issue"]
        for k, v in ctx.items():
            value = value.replace("{" + k + "}", str(v))
        return value
    if isinstance(value, list):
        return [fill(v, ctx) for v in value]
    if isinstance(value, dict):
        return {k: fill(v, ctx) for k, v in value.items()}
    return value


def result_text(result) -> str:
    return " ".join(getattr(c, "text", "") for c in result.content)[:300]


async def discover_context(client: Client, repo: str | None, issue: int | None) -> dict[str, Any]:
    """Pick a real repo + issue number from the account so questions make sense."""
    if repo is None:
        counts = await client.call_tool("count_open_issues", {})
        per_repo = (counts.structured_content or {}).get("per_repo") or []
        if per_repo:
            repo = per_repo[0]["repo"]
        else:
            repos = (await client.call_tool("list_my_repos", {"limit": 1})).structured_content or {}
            if not repos.get("repos"):
                sys.exit("Could not find any repos on this account. Pass --repo owner/name.")
            repo = repos["repos"][0]["full_name"]
    if issue is None:
        issues = (await client.call_tool("list_issues", {"repo": repo, "limit": 1})).structured_content or {}
        issue = issues["issues"][0]["number"] if issues.get("issues") else 1
    return {"repo": repo, "owner": repo.split("/")[0], "issue": issue}


# ------------------------------------------------------------------ main loop


async def run(args: argparse.Namespace) -> int:
    if args.mock:
        from github_mcp.fake_github import FakeGitHub
        from github_mcp.github_client import GitHubClient
        from github_mcp.server import build_server

        gh = GitHubClient("test-token", transport=FakeGitHub().transport(), max_retries=0)
        target: Any = build_server(gh, enable_writes=True)  # in-process server
    else:
        if not os.environ.get("GITHUB_TOKEN"):
            sys.exit("Set GITHUB_TOKEN (or use --mock).")
        target = StdioServerParameters(
            command=sys.executable,
            args=["-m", "github_mcp.server"],
            env={"GITHUB_TOKEN": os.environ["GITHUB_TOKEN"], "GITHUB_MCP_ENABLE_WRITES": "true"},
        )

    if args.provider == "oracle":
        provider: Any = OracleProvider()
    elif args.provider == "anthropic":
        provider = AnthropicProvider(args.model or "claude-opus-5-5")
    else:
        base = args.base_url or "http://localhost:11434/v1"
        key = os.environ.get(args.api_key_env) if args.api_key_env else None
        provider = OpenAICompatibleProvider(base, args.model or "qwen2.5:7b", key)

    questions = json.loads((HERE / "questions.json").read_text())
    if args.limit:
        questions = questions[: args.limit]

    rows: list[dict[str, Any]] = []
    async with Client(target) as client:
        tools = (await client.list_tools()).tools
        system = SYSTEM_PROMPT + "\n\n" + (client.instructions or "")
        ctx = (
            {"repo": "demo-user/todo-app", "owner": "demo-user", "issue": 1}
            if args.mock
            else await discover_context(client, args.repo, args.issue)
        )
        print(f"Provider: {provider.name} | server: {'mock' if args.mock else 'live'} | context: {ctx}\n")

        for q in questions:
            q = {**q, "text": fill(q["question"], ctx), "example_args": fill(q["example_args"], ctx)}
            row: dict[str, Any] = {"id": q["id"], "question": q["text"], "expected": q["expected"]}
            t0 = time.perf_counter()
            try:
                chosen, call_args = await provider.choose(q, tools, system)
            except Exception as exc:  # the model endpoint failed, not our server
                row.update(outcome="LLM_ERROR", detail=f"{type(exc).__name__}: {exc}"[:300])
                rows.append(row)
                print(f"[{q['id']:>2}] LLM_ERROR    {row['detail']}")
                continue
            row.update(chosen=chosen, args=call_args)

            if not q["expected"]:
                row["outcome"] = "PASS" if chosen is None else "WRONG_TOOL"
            elif chosen not in q["expected"]:
                row["outcome"] = "WRONG_TOOL"
            else:
                call_args = {k: v for k, v in call_args.items() if k != "confirmation_token"}  # never confirm
                result = await client.call_tool(chosen, call_args)
                text = result_text(result)
                row["detail"] = text
                # The SDK hides unhandled exceptions behind a bare "Error executing tool <name>".
                # A handled ToolError keeps its message after a colon.
                crashed = result.is_error and re.fullmatch(r"Error executing tool [\w-]+", text.strip()) is not None
                if crashed:
                    row["outcome"] = "TOOL_FAILURE"  # unhandled exception inside the tool
                elif result.is_error and not q.get("expect_error"):
                    row["outcome"] = "TOOL_FAILURE"  # handled, but the call should have worked
                elif q.get("expect_error") and not result.is_error:
                    row["outcome"] = "TOOL_FAILURE"  # should have reported a clean error
                else:
                    row["outcome"] = "PASS"
            row["seconds"] = round(time.perf_counter() - t0, 2)
            rows.append(row)
            mark = {"PASS": "PASS        ", "WRONG_TOOL": "WRONG_TOOL  ", "TOOL_FAILURE": "TOOL_FAILURE"}[row["outcome"]]
            print(f"[{q['id']:>2}] {mark} expected={q['expected'] or ['(none)']} chosen={chosen}")

    # ------------------------------------------------------------------ report
    counts = Counter(r["outcome"] for r in rows)
    scored = len(rows) - counts["LLM_ERROR"]
    print("\n================ SUMMARY ================")
    for k in ("PASS", "WRONG_TOOL", "TOOL_FAILURE", "LLM_ERROR"):
        pct = f"{100 * counts[k] / scored:.0f}%" if scored and k != "LLM_ERROR" else ""
        print(f"{k:<13} {counts[k]:>3}  {pct}")
    print(f"Right tool chosen: {counts['PASS'] + counts['TOOL_FAILURE']}/{scored}")

    confusion: dict[str, Counter] = defaultdict(Counter)
    for r in rows:
        if r["outcome"] == "WRONG_TOOL":
            confusion[(r["expected"] or ["(none)"])[0]][r.get("chosen") or "(no tool)"] += 1
    if confusion:
        print("\nWrong-tool confusion (expected -> chosen): fix these descriptions first")
        for exp, c in confusion.items():
            print(f"  {exp:<22} -> {dict(c)}")
    failures = [r for r in rows if r["outcome"] == "TOOL_FAILURE"]
    if failures:
        print("\nTool failures: fix error handling / validation")
        for r in failures:
            print(f"  #{r['id']} {r['chosen']}: {r.get('detail', '')[:150]}")

    out_dir = HERE / "results"
    out_dir.mkdir(exist_ok=True)
    out = out_dir / f"{time.strftime('%Y%m%d-%H%M%S')}-{provider.name.replace(':', '_').replace('/', '_')}.json"
    out.write_text(json.dumps({"provider": provider.name, "mock": args.mock, "context": ctx,
                               "summary": dict(counts), "rows": rows}, indent=2))
    print(f"\nSaved: {out}")
    return 0


def main() -> None:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--provider", choices=["ollama", "openai", "anthropic", "oracle"], default="ollama")
    p.add_argument("--model", help="Model name (default: qwen2.5:7b for ollama/openai, claude-opus-5-5 for anthropic)")
    p.add_argument("--base-url", help="OpenAI-compatible base URL (default: Ollama at http://localhost:11434/v1)")
    p.add_argument("--api-key-env", help="Name of the env var holding the API key for --provider openai")
    p.add_argument("--mock", action="store_true", help="Use the built-in fake GitHub (no token, fully offline)")
    p.add_argument("--repo", help="Live mode: repo to use in questions (default: your repo with most open issues)")
    p.add_argument("--issue", type=int, help="Live mode: issue number to use in questions")
    p.add_argument("--limit", type=int, help="Only run the first N questions")
    sys.exit(asyncio.run(run(p.parse_args())))


if __name__ == "__main__":
    main()
