"""Overlapping tool calls must not freeze the server.

The SDK runs each tool call in its own thread and all calls share one SQLite connection. Unserialised, one
thread can hold the GIL while it waits for SQLite's connection lock, while another holds that lock and waits
for the GIL to run a Python SQL function (the privacy rules use them). Nothing in the process runs after that,
so the calls are made in a child process that can be killed.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

from new_outlook_mcp import privacy
from new_outlook_mcp.model import MessageRecord

CHILD = """
import sys
import anyio
from mcp import Client
from new_outlook_mcp.server import build_server

CALLS = {
    "read": [("get_email", {"email_id": "1"}), ("get_email", {"email_id": "2"}),
             ("search_emails", {"query": "budget", "limit": 50}), ("search_emails", {"query": "lorem", "limit": 50})],
    "sync": [("search_emails", {"query": "budget", "limit": 50, "sync_first": True}), ("get_email", {"email_id": "1"}),
             ("sync_now", {"source": "hxstore"}), ("search_emails", {"query": "lorem", "limit": 50})],
}

async def main(db, kind, rounds):
    async with Client(build_server(db)) as c:
        async def one(name, args):
            result = await c.call_tool(name, args)
            assert not result.is_error, result.content
        for _ in range(rounds):
            async with anyio.create_task_group() as tg:
                for name, args in CALLS[kind]:
                    tg.start_soon(one, name, args)

anyio.run(main, sys.argv[1], sys.argv[2], int(sys.argv[3]))
print("done")
"""


@pytest.mark.parametrize(("kind", "rounds"), [("read", 100), ("sync", 10)])
def test_overlapping_calls_do_not_deadlock(archive, kind, rounds):
    with archive.transaction():
        for i in range(400):
            archive.upsert(MessageRecord(
                source="legacy", source_key=str(i), message_id=f"m{i}@example.org", subject=f"Budget {i}",
                from_addr="a@example.org", body_text="lorem ipsum " * 50))
    rules = privacy.Rules()
    rules.add("subject_keywords", ["secret"])  # makes every query call a Python SQL function
    privacy.save_rules(rules)
    # Not subprocess.run: conftest replaces it.
    child = subprocess.Popen([sys.executable, "-c", CHILD, str(archive.path), kind, str(rounds)],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        out, err = child.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        child.kill()
        child.communicate()
        pytest.fail("the server froze on overlapping calls")
    assert child.returncode == 0 and out.strip() == "done", err[-3000:]
