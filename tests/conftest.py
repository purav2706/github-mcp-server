import pytest
from mcp import Client

from github_mcp.fake_github import FakeGitHub
from github_mcp.github_client import GitHubClient
from github_mcp.server import build_server


@pytest.fixture
def fake():
    return FakeGitHub()


def make_client(fake, *, writes=False, token="test-token"):
    gh = GitHubClient(token, transport=fake.transport(), max_retries=1)
    # In-process connection: the real MCP protocol path, no subprocess needed.
    return Client(build_server(gh, enable_writes=writes))
