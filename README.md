# GitHub MCP Server (Python)

A small, safe [Model Context Protocol](https://modelcontextprotocol.io) server that gives an AI assistant
access to **your** GitHub account, plus an **eval harness** that measures how well a model picks its tools.

> Plain web search can't answer *"how many open issues are left across my 15 repos?"*. It can't log in.
> An MCP server is the bridge: it exposes small, well-described **tools**, and the model decides which one to call.

- **Python MCP SDK v2** (`MCPServer`) + **GitHub REST API** via `httpx`
- **Zero cost**: GitHub's API is free, and the eval runs on a free local model (Ollama) or fully offline
- **Read-first**: 9 read-only tools. Write tools are **off by default** and always need confirmation
- **No delete tools at all**
- **21 tests**, all offline (a fake GitHub is built in)

## Tools

| Tool | Kind | What it answers |
|---|---|---|
| `get_my_profile` | read | Who am I, followers, repo counts |
| `list_my_repos` | read | Which repos do I have / pushed to recently |
| `get_repo_details` | read | Default branch, stars, license, topics of one repo |
| `count_open_issues` | read | **Open issues across all my repos**, with per-repo breakdown (PRs excluded) |
| `list_issues` | read | Issues in one repo, filter by state / labels / assignee |
| `get_issue` | read | One issue in full, with latest comments |
| `search_issues` | read | Keyword search over issues (your repos, or all of GitHub) |
| `list_pull_requests` | read | PRs in one repo |
| `list_labels` | read | Labels defined in one repo |
| `create_issue` | write, confirm | Open a new issue |
| `add_labels_to_issue` | write, confirm | Add labels to an issue or PR |
| `comment_on_issue` | write, confirm | Comment on an issue or PR |

### How confirmation works

Write tools are only registered when `GITHUB_MCP_ENABLE_WRITES=true`. Even then, every write is two steps:

1. The model calls `create_issue(...)` **without** a token. Nothing is written. The server returns a
   preview and a one-time `confirmation_token`.
2. The model shows the preview to you. Only after you say yes does it call again with the **same
   arguments** plus the token.

The token is bound to a hash of the exact arguments, works once, and expires in 5 minutes. A preview for
"add label `bug`" can't be reused to add `wontfix`. Write tools also carry MCP `ToolAnnotations`
(`readOnlyHint=false`), so clients like Claude Desktop ask you before each call too.

## Setup

**1. Install** (Python 3.10+)

```bash
git clone <your-repo-url> github-mcp-server && cd github-mcp-server
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest                                                 # 21 passed, no token needed
```

**2. Create a GitHub token.** Go to <https://github.com/settings/personal-access-tokens> and create a
**fine-grained** token.
- Repository access: *All repositories* (or the ones you want)
- Permissions, read-only use: **Metadata: Read**, **Issues: Read**, **Pull requests: Read**
- Only if you enable writes: **Issues: Read and write**

Keep the token out of git. `.env` is already in `.gitignore`; see `.env.example`.

**3. Connect it to a client.**

Claude Desktop (`claude_desktop_config.json`, Settings > Developer > Edit Config):

```json
{
  "mcpServers": {
    "github": {
      "command": "/ABSOLUTE/PATH/github-mcp-server/.venv/bin/github-mcp-server",
      "env": { "GITHUB_TOKEN": "github_pat_...", "GITHUB_MCP_ENABLE_WRITES": "false" }
    }
  }
}
```

Claude Code:

```bash
claude mcp add github -e GITHUB_TOKEN=github_pat_... -- /ABSOLUTE/PATH/.venv/bin/github-mcp-server
```

Debug it visually with the MCP Inspector (needs Node):

```bash
npx @modelcontextprotocol/inspector .venv/bin/github-mcp-server
```

Then ask: *"How many open issues do I have across all my repos, and which repo has the most?"*

## Eval harness

`evals/questions.json` has **50 questions**, each with the tool(s) that should be chosen. Two of them
("delete my repo") should get **no** tool call. Three should return a clean error (repo that doesn't exist,
issue #99999).

`evals/run_eval.py` sends each question + the tool list to a model, takes the **first tool it picks**, and
runs that tool through the server. Every question lands in one bucket:

| Outcome | Meaning | What to fix |
|---|---|---|
| `PASS` | Right tool, tool worked | – |
| `WRONG_TOOL` | Model picked another tool, or none | **Tool descriptions** are unclear |
| `TOOL_FAILURE` | Right tool, but it crashed or errored unexpectedly | **Error handling** / validation |
| `LLM_ERROR` | The model endpoint itself failed | Not counted against the server |

It also prints a confusion list (*expected `count_open_issues` -> chosen `list_issues` ×3*), which tells you
exactly which description to rewrite. Results are saved to `evals/results/*.json`.

The eval can never change your GitHub: it only ever makes the first (preview) call of a write tool and
strips any confirmation token.

```bash
# 1) Offline self-check, no model, no token. Any failure here is a server bug.
python evals/run_eval.py --mock --provider oracle

# 2) Free local model with Ollama (https://ollama.com), against the fake GitHub
ollama pull qwen2.5:7b
python evals/run_eval.py --mock --provider ollama

# 3) Same model against YOUR real account (read-only; uses GITHUB_TOKEN)
export GITHUB_TOKEN=github_pat_...
python evals/run_eval.py --provider ollama            # auto-picks your repo with most open issues
python evals/run_eval.py --provider ollama --repo you/your-repo --issue 3

# Other providers
python evals/run_eval.py --provider openai --base-url https://api.groq.com/openai/v1 \
    --api-key-env GROQ_API_KEY --model llama-3.3-70b-versatile          # Groq free tier
pip install -e ".[anthropic]" && python evals/run_eval.py --provider anthropic   # Claude, paid
```

Compare models, or compare before/after rewriting a description: that's the whole point.
The oracle run already paid for itself: it caught a real crash in `count_open_issues` (an `await` inside a
generator expression) that's now fixed and covered by a regression test.

## Project layout

```
src/github_mcp/
  server.py          # MCP server: tool definitions + descriptions, entry point
  github_client.py   # GitHub REST wrapper: auth, retries, pagination, friendly errors
  confirmations.py   # Two-step confirmation tokens for write tools
  fake_github.py     # In-memory fake GitHub (tests + --mock evals)
evals/
  questions.json     # 50 questions with expected tools
  run_eval.py        # The harness
tests/               # pytest, fully offline
docs/INTERVIEW_NOTES.md   # Design decisions explained for interviews
```

## Error handling, in short

- Every GitHub failure becomes a message written **for the model**: what went wrong and what to do next
  (401 bad token, 403 missing scope vs. rate limit with reset time, 404 "check the name with `list_my_repos`",
  410 issues disabled, 422 validation).
- Errors are raised as MCP `ToolError`, so the client gets `isError: true` with the message, and the model
  can recover instead of guessing.
- Network errors and 5xx are retried with backoff; 4xx are not (retrying a wrong request won't fix it).
- Inputs are validated by the schema (limits 1-100, issue number >= 1, repo format), before any API call.
- `repo` accepts `owner/name`, a GitHub URL, or just `name` for your own repos.

## Limits worth knowing

- `count_open_issues` uses GitHub's search API (counts are exact; per-repo breakdown covers the first 1000
  issues). Search covers repos you **own**, not org repos, and can lag a few seconds behind new issues.
- Search API rate limit is 30 requests/minute; core API is 5,000/hour with a token.
