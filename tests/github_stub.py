"""A stand-in for GitHub's issues API: what ``POST /issues`` would send, never sent.

The test suite refuses every network call (``tests/conftest.py``). A test of the
feedback route configures it with this stub and asserts the requests it records.
"""

from __future__ import annotations

import json
import urllib.request


class _Answer:
    """A response from GitHub's API: its JSON body is all the route reads."""

    def __init__(self, body: dict):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self) -> bytes:
        return json.dumps(self._body).encode()


def stub_github_issues(
    monkeypatch, *, repo: str = "exemple/books", private: bool = True
) -> list[dict]:
    """Configure the feedback route for *repo* and record each issue instead of filing it.

    The route first asks GitHub whether *repo* is private; the stub answers *private*.
    Returns the list the issue requests land in, as ``{"url", "payload", "token"}``.
    """
    sent: list[dict] = []

    def urlopen(request, timeout):
        if request.get_method() == "GET":
            assert request.full_url == f"https://api.github.com/repos/{repo}"
            return _Answer({"full_name": repo, "private": private})
        sent.append(
            {
                "url": request.full_url,
                "payload": json.loads(request.data),
                "token": request.get_header("Authorization"),
            }
        )
        return _Answer({"html_url": f"https://github.com/{repo}/issues/{len(sent)}"})

    monkeypatch.setenv("GITHUB_ISSUES_TOKEN", "test-token")
    monkeypatch.setenv("KOMPTINE_ISSUES_REPO", repo)
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return sent
