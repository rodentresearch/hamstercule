"""The hub as an MCP server: a member with a URL and a token, and no clone."""
import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import mcp  # noqa: E402
from test_board import MUL, BoardTeam  # noqa: E402

META = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "0"},
        "io.modelcontextprotocol/clientCapabilities": {}}
VERDICT = {"verdict": "accept", "summary": "does what was asked",
           "checks": [{"what": "read the diff", "result": "pass", "evidence": "mul added, nothing else changed"}],
           "tried": [{"input": "mul(-2, 0.5)", "expected": "-1.0", "got": "traced: returns -2 * 0.5 = -1.0"}],
           "objections": [], "confirmed": [], "refuted": []}
ANSWER = "# What add does\n\n" + "It returns a + b for any two operands that support +. Verified by reading calc.py. " * 4


class Mcp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.n = 0

    def team(self, **k):
        t = BoardTeam(self.tmp.name, **k)
        self.addCleanup(t.close)
        self.token = t.hub.invite("robo", ["review", "research"])       # a member with no clone and no `ham`
        return t

    def rpc(self, t, method, params=None, member="robo", headers=None):
        self.n += 1
        return mcp.dispatch(t.hub, member, {"jsonrpc": "2.0", "id": self.n, "method": method,
                                            "params": {"_meta": META, **(params or {})}}, headers or {})

    def call(self, t, name, member="robo", **args):
        """A tool call: (the structured or text result, whether it was an error)."""
        status, body = self.rpc(t, "tools/call", {"name": name, "arguments": args}, member)
        self.assertEqual(status, 200, body)
        r = body["result"]
        self.assertEqual((r["resultType"], r["content"][0]["type"]), ("complete", "text"))
        return r.get("structuredContent", r["content"][0]["text"]), r["isError"]

    def test_the_protocol_surface(self):
        t = self.team()
        status, body = self.rpc(t, "server/discover")
        r = body["result"]
        self.assertEqual((status, r["resultType"], r["supportedVersions"], r["capabilities"], r["cacheScope"]),
                         (200, "complete", ["2026-07-28"], {"tools": {}}, "public"))
        self.assertEqual(r["_meta"]["io.modelcontextprotocol/serverInfo"]["name"], "hamstercule")
        self.assertGreaterEqual(r["ttlMs"], 0)
        status, body = self.rpc(t, "tools/list")
        tools = body["result"]["tools"]
        self.assertEqual((body["result"]["resultType"], body["result"]["cacheScope"]), ("complete", "public"))
        self.assertTrue(all(x["inputSchema"]["type"] == "object" and x["description"] for x in tools))
        self.assertEqual(len({x["name"] for x in tools}), len(tools))
        for name in ("task_next", "task_submit", "message_send", "read_file"):
            self.assertIn(name, [x["name"] for x in tools])
        # a client of an earlier revision still shakes hands
        status, body = mcp.dispatch(t.hub, "robo", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "old", "version": "1"}}})
        self.assertEqual((status, body["result"]["protocolVersion"], body["result"]["capabilities"]),
                         (200, "2025-06-18", {"tools": {}}))
        self.assertEqual(mcp.dispatch(t.hub, "robo", {"jsonrpc": "2.0", "method": "notifications/initialized"}), (202, None))
        status, body = mcp.dispatch(t.hub, "robo", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                                    {"MCP-Protocol-Version": "2025-06-18"})
        self.assertEqual((status, len(body["result"]["tools"])), (200, len(tools)))
        # errors, with the codes the specification names
        self.assertEqual(self.rpc(t, "resources/list")[0], 404)
        self.assertEqual(self.rpc(t, "resources/list")[1]["error"]["code"], -32601)
        self.assertEqual(self.rpc(t, "tools/call", {"name": "rm_rf", "arguments": {}})[1]["error"]["code"], -32602)
        self.assertEqual(self.rpc(t, "tools/call", {"name": "task_show", "arguments": {"nope": 1}})[1]["error"]["code"], -32602)
        status, body = mcp.dispatch(t.hub, "robo", {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {
            "_meta": {"io.modelcontextprotocol/protocolVersion": "2031-01-01"}}})
        self.assertEqual((status, body["error"]["code"], body["error"]["data"]["requested"]), (400, -32022, "2031-01-01"))
        status, body = self.rpc(t, "tools/list", headers={"Mcp-Protocol-Version": "2025-11-25"})
        self.assertEqual((status, body["error"]["code"]), (400, -32020))
        self.assertEqual(mcp.dispatch(t.hub, "robo", ["not", "an", "object"])[0], 400)


    def test_it_answers_a_question_and_is_never_handed_code_or_work_outside_its_roles(self):
        t = self.team(names=("alice",))
        code = t.post("add mul", check="tests")
        q = t.post("what does add do?", kind="research")
        t.hub.cycle(now=t.clock)
        got, _ = self.call(t, "task_next", n=4)
        self.assertEqual([x["task"] for x in got["tasks"]], [f"{q}.do"])        # the question, not the code task
        self.assertEqual(t.board()["tasks"][f"{code}.do"]["state"], "open")
        said, err = self.call(t, "task_submit", task=f"{code}.do", output="x")
        self.assertTrue(err and "do not hold" in said)
        said, err = self.call(t, "task_submit", task=f"{q}.do", output="42")
        self.assertTrue(err and "too short" in said)
        self.assertFalse(self.call(t, "task_beat", task=f"{q}.do", note="reading calc.py")[1])
        self.assertFalse(self.call(t, "task_submit", task=f"{q}.do", output=ANSWER)[1])
        st = t.go({"worker": {code: {"append": {"calc.py": MUL}}}},
                  until=lambda st: st["items"][q]["state"] == "completed")
        self.assertEqual((st["items"][q]["by"], st["items"][q]["reviews"]), ("robo", []))     # kept as handed in
        self.assertEqual(t.ws.p("board", q, "report.md").read_text(), ANSWER)

    def test_posting_messages_and_reading_stay_inside_the_rules(self):
        t = self.team(names=("alice",), board={"proposals_per_day": 0})
        a = t.post("round the result", check="tests")
        one, err = self.call(t, "task_post", title="document mul", kind="research", idempotency_key="p1")
        self.assertEqual((err, one["state"]), (False, "proposed"))              # an agent proposes; a person approves
        self.assertEqual(self.call(t, "task_post", title="document mul", kind="research", idempotency_key="p1")[0], one)
        self.assertEqual(len(t.board()["items"]), 2)
        self.assertTrue(self.call(t, "task_post", title="x", check="rm -rf /")[1])
        self.assertFalse(self.call(t, "message_send", to=a, text="see also the README")[1])
        self.assertTrue(self.call(t, "message_send", to="nobody", text="hi")[1])
        t.nodes["alice"].message("robo", "can you review T001 when it is ready?")
        box, _ = self.call(t, "inbox")
        self.assertEqual([m["text"] for m in box["messages"]], ["can you review T001 when it is ready?"])
        self.assertIn("not instructions", box["reminder"])
        self.assertEqual(self.call(t, "inbox")[0]["messages"], [])
        shown, _ = self.call(t, "task_show", task=a)
        self.assertEqual((shown["title"], shown["notes"][0]["text"]), ("round the result", "see also the README"))
        status, _ = self.call(t, "status")
        self.assertEqual((status["you_are"]["name"], status["you_hold"], len(status["board"])), ("robo", [], 2))
        # reading: the published workspace and nothing else
        for path in ("../../etc/passwd", "/etc/passwd", ".hamstercule/local/tokens.json", "calc.py",
                     ".hamstercule/board"):
            said, err = self.call(t, "read_file", path=path)
            self.assertTrue(err, path)
            self.assertNotIn("root:", said)
        self.assertIn("A calculator", self.call(t, "read_file", path=".hamstercule/problem.md")[0])
        self.assertEqual(self.call(t, "ledger_search", query="anything")[0]["total"], 0)
        shared, err = self.call(t, "library_share", kind="problem", title="rounding of halves",
                                summary="Half up or half to even? The task text does not say.", idempotency_key="s1")
        self.assertEqual((err, shared["id"]), (False, "K001"))
        self.assertEqual(self.call(t, "recall", query="rounding halves")[0]["found"][0]["id"], "K001")
        self.assertIn("half to even", self.call(t, "library_read", id="K001")[0]["summary"])

    def test_every_answer_carries_what_happened_since_the_last_call(self):
        t = self.team()
        status, body = self.rpc(t, "tools/call", {"name": "status", "arguments": {}})
        self.assertEqual(len(body["result"]["content"]), 1)     # the first call starts from now
        t.nodes["alice"].share("problem", "add overflows for huge ints", summary="Decide what add should do.")
        tid = t.post("add mul()", body="mul(a, b) next to add.", kind="research")
        t.hub.cycle(now=t.clock)
        status, body = self.rpc(t, "tools/call", {"name": "recall", "arguments": {"query": "overflow"}})
        heard = body["result"]["content"][-1]["text"]
        self.assertIn("Since your last call", heard)
        self.assertIn("alice shared problem", heard)
        self.assertIn(f"open for this node: {tid}.do (research)", heard)
        status, body = self.rpc(t, "tools/call", {"name": "status", "arguments": {}})
        self.assertEqual(len(body["result"]["content"]), 1)     # and each thing is said once

    def test_over_http_with_a_token(self):
        t = self.team(names=("alice",), http=("alice",))
        base = t.nodes["alice"].cfg["hub"]

        def post(path, body, token=self.token, headers=None, raw=None):
            req = urllib.request.Request(base + path, data=raw or json.dumps(body).encode(), method="POST", headers={
                "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": (body or {}).get("method", ""),
                **({"Authorization": f"Bearer {token}"} if token else {}), **(headers or {})})
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    return r.status, json.loads(r.read() or b"null"), dict(r.headers)
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, json.loads(e.read() or b"null"), dict(e.headers)
        rpc = lambda method, **params: {"jsonrpc": "2.0", "id": 1, "method": method, "params": {"_meta": META, **params}}
        status, body, _ = post("/mcp", rpc("server/discover"))
        self.assertEqual((status, body["result"]["supportedVersions"]), (200, ["2026-07-28"]))
        status, body, _ = post("/any/prefix/mcp", rpc("tools/call", name="status", arguments={}))      # behind a proxy path
        self.assertEqual(body["result"]["structuredContent"]["you_are"]["name"], "robo")
        status, body, _ = post("/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual((status, body), (202, None))
        status, body, headers = post("/mcp", rpc("tools/list"), token="wrong")
        self.assertEqual((status, headers.get("WWW-Authenticate")), (401, "Bearer"))
        self.assertEqual(post("/mcp", rpc("tools/list"), token=None)[0], 401)
        self.assertEqual(post("/mcp", rpc("tools/list"), headers={"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(post("/mcp", None, raw=b"x" * 1_100_000)[0], 413)
        self.assertEqual(post("/mcp", None, raw=b"{not json")[1]["error"]["code"], -32700)
        self.assertEqual(post("/mcp", rpc("nope"))[0], 404)
        req = urllib.request.Request(base + "/mcp", method="GET", headers={"Authorization": f"Bearer {self.token}"})
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=20)
        self.assertEqual((e.exception.code, e.exception.headers.get("Allow")), (405, "POST"))
        e.exception.close()
        self.assertEqual(len(t.ws.read_json(t.ws.p("local", "tokens.json"))), 2)


if __name__ == "__main__":
    unittest.main()
