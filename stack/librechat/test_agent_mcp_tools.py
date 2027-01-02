"""Tests for agent_mcp_tools: the tools an agent ends up with, and the
MCP client that lists them."""
import email.message
import json
import unittest
from unittest import mock

import agent_mcp_tools
from agent_mcp_tools import ALL, DEV, PIN, list_tools, plan, post

URL = "http://mcp.test/mcp"
ORCHESTRATOR = "agent_dHBQk5IXAyMXvWUj3rtqz"
IMPLEMENTER = "agent_0xxxow83sEf38S-oaweGj"
READ_ONLY_FS = [PIN + "filesystem", "read_text_file_mcp_filesystem"]
_MAIL = [PIN + "mail", ALL + "mail"]


class PlanTest(unittest.TestCase):

    def test_expands_pinned_server_without_tools(self):
        tools, _ = plan({"id": "x", "tools": [PIN + "drawio"]}, {})
        self.assertIn(ALL + "drawio", tools)

    def test_expands_kagi(self):
        tools, _ = plan({"id": "x", "tools": [PIN + "kagi"]}, {})
        self.assertIn(ALL + "kagi", tools)

    def test_dev_servers_are_expanded_and_deferred(self):
        self.assertLessEqual(set(DEV), set(agent_mcp_tools.EXPAND))
        self.assertLessEqual(set(DEV), set(agent_mcp_tools.DEFER))
        self.assertLessEqual(set(agent_mcp_tools.DEFER),
                             set(agent_mcp_tools.ENDPOINTS))

    def test_keeps_a_selection(self):
        agent = {"id": "x",
                 "tools": [PIN + "office", "make_chart_mcp_office"]}
        tools, _ = plan(agent, {})
        self.assertNotIn(ALL + "office", tools)

    def test_never_expands_filesystem_shell_or_github(self):
        pins = [PIN + name for name in ("filesystem", "shell", "github")]
        tools, _ = plan({"id": ORCHESTRATOR, "tools": pins}, {})
        for server in ("filesystem", "shell", "github"):
            self.assertNotIn(ALL + server, tools)

    def test_orchestrators_and_implementers_drop_delegated_servers(self):
        # Ops (with Home Assistant), GitHub, GitLab and Jenkins go through
        # subagents; the filesystem tools and other options stay.
        delegated = [ALL + server for server in (
            "homeassistant", "github", "grafana", "gitlab", "jenkins")]
        for agent_id in (ORCHESTRATOR, IMPLEMENTER):
            tools, options = plan({"id": agent_id,
                                   "tools": READ_ONLY_FS + delegated,
                                   "tool_options": {"q_mcp_grafana": {},
                                                    "r_mcp_office": {}}}, {})
            with self.subTest(agent_id=agent_id):
                self.assertEqual(tools[:2], READ_ONLY_FS)
                self.assertFalse(set(delegated) & set(tools))
                self.assertEqual(options, {"r_mcp_office": {}})

    def test_only_implementers_run_code_on_the_host(self):
        entries = [prefix + server for server in
                   ("jupyter", "tmux", "emacs")
                   for prefix in (PIN, ALL)]
        options = {"r_mcp_jupyter": {}, "r_mcp_tmux": {}, "r_mcp_emacs": {}}
        deferred = {"r_mcp_jupyter": {"defer_loading": True},
                    "r_mcp_tmux": {}, "r_mcp_emacs": {}}
        for agent_id, before, expected, expected_options in (
                (ORCHESTRATOR, entries, [], {}),
                (IMPLEMENTER, [], entries, deferred)):
            tools, kept = plan({"id": agent_id, "tool_options": options,
                                "tools": READ_ONLY_FS + before},
                               {"jupyter": ["r"]})
            with self.subTest(agent_id=agent_id):
                self.assertEqual([tool for tool in tools if tool.endswith(
                    ("_jupyter", "_tmux", "_emacs"))], expected)
                self.assertEqual(kept, expected_options)

    def test_only_orchestrators_lose_shell(self):
        shell = [PIN + "shell", "shell_exec_mcp_shell"]
        for agent_id, expected in ((ORCHESTRATOR, []), (IMPLEMENTER, shell),
                                   ("x", shell)):
            tools, _ = plan({"id": agent_id, "tools": shell}, {})
            with self.subTest(agent_id=agent_id):
                self.assertEqual([tool for tool in tools
                                  if tool.endswith("_shell")], expected)

    def test_only_orchestrators_lose_live_data(self):
        live = [prefix + server for server in ("flights", "stocks", "weather")
                for prefix in (PIN, ALL, "one_tool_mcp_")]
        for agent_id, expected in ((ORCHESTRATOR, []), (IMPLEMENTER, live),
                                   ("x", live)):
            tools, _ = plan({"id": agent_id, "tools": live}, {})
            with self.subTest(agent_id=agent_id):
                self.assertEqual([tool for tool in tools if tool in live],
                                 expected)

    def test_only_orchestrators_get_mail(self):
        for agent_id, expected in ((ORCHESTRATOR, _MAIL), (IMPLEMENTER, []),
                                   ("x", [])):
            tools, _ = plan({"id": agent_id, "tools": READ_ONLY_FS}, {})
            with self.subTest(agent_id=agent_id):
                self.assertEqual([tool for tool in tools
                                  if tool.endswith("_mail")], expected)

    def test_keeps_an_orchestrators_mail_selection(self):
        selection = [PIN + "mail", "draft_mail_mcp_mail"]
        tools, _ = plan({"id": ORCHESTRATOR, "tools": selection}, {})
        self.assertEqual(tools, selection)

    def test_implementer_gets_full_filesystem(self):
        tools, _ = plan({"id": IMPLEMENTER, "tools": READ_ONLY_FS}, {})
        self.assertIn(ALL + "filesystem", tools)

    def test_other_agents_get_no_new_servers(self):
        tools, _ = plan({"id": "x", "tools": READ_ONLY_FS}, {})
        self.assertEqual(tools, READ_ONLY_FS)

    def test_defers_tools_of_attached_servers_only(self):
        agent = {"id": "x", "tools": [PIN + "homeassistant"],
                 "tool_options": {"HassTurnOn_mcp_homeassistant":
                                  {"describe_intent": True}}}
        deferred = {"homeassistant": ["HassTurnOn"], "jupyter": ["run"]}
        _, options = plan(agent, deferred)
        self.assertEqual(options, {"HassTurnOn_mcp_homeassistant": {
            "describe_intent": True, "defer_loading": True}})

    def test_second_run_changes_nothing(self):
        deferred = {"grafana": ["query"]}
        tools, options = plan({"id": ORCHESTRATOR, "tools": READ_ONLY_FS},
                              deferred)
        again = plan({"id": ORCHESTRATOR, "tools": tools,
                      "tool_options": options}, deferred)
        self.assertEqual(again, (tools, options))

    def test_defers_selected_tools_without_a_pin(self):
        agent = {"id": "x", "tools": ["HassTurnOn_mcp_homeassistant"]}
        _, options = plan(agent, {"homeassistant": ["HassTurnOn"]})
        self.assertTrue(
            options["HassTurnOn_mcp_homeassistant"]["defer_loading"])


class FakeResponse:
    """Stands in for urlopen's response."""

    def __init__(self, body, content_type="application/json", session=None):
        self.body = body.encode()
        self.headers = email.message.Message()
        self.headers["Content-Type"] = content_type
        if session:
            self.headers["Mcp-Session-Id"] = session

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def tools_reply(names, cursor=None):
    result = {"tools": [{"name": name} for name in names]}
    if cursor:
        result["nextCursor"] = cursor
    return FakeResponse(json.dumps({"result": result}))


class ClientTest(unittest.TestCase):

    def test_post_reads_json_and_keeps_session(self):
        reply = FakeResponse('{"result": 1}', session="s1")
        with mock.patch.object(agent_mcp_tools.urllib.request, "urlopen",
                               return_value=reply):
            self.assertEqual(post(URL, {}, {"id": 1}), ({"result": 1}, "s1"))

    def test_post_reads_last_event_of_a_stream(self):
        stream = ('data: {"method": "notifications/progress"}\n\n'
                  'event: message\ndata: {"result": 2}\n\n')
        reply = FakeResponse(stream, "text/event-stream")
        with mock.patch.object(agent_mcp_tools.urllib.request, "urlopen",
                               return_value=reply) as urlopen:
            self.assertEqual(post(URL, {}, {"id": 1}, "s1")[0],
                             {"result": 2})
        self.assertEqual(urlopen.call_args[0][0].get_header("Mcp-session-id"),
                         "s1")

    def test_post_returns_nothing_for_a_notification(self):
        with mock.patch.object(agent_mcp_tools.urllib.request, "urlopen",
                               return_value=FakeResponse("")):
            self.assertEqual(post(URL, {}, {"method": "n"}, "s1"),
                             (None, "s1"))

    def test_list_tools_follows_cursor(self):
        replies = [FakeResponse("{}", session="s1"), FakeResponse(""),
                   tools_reply(["a"], "next"), tools_reply(["b"])]
        with mock.patch.object(agent_mcp_tools.urllib.request, "urlopen",
                               side_effect=replies) as urlopen:
            self.assertEqual(list_tools(URL, None), ["a", "b"])
        last = json.loads(urlopen.call_args_list[3][0][0].data)
        self.assertEqual(last["params"], {"cursor": "next"})

    def test_list_tools_refuses_an_empty_list(self):
        replies = [FakeResponse("{}"), FakeResponse(""), tools_reply([])]
        with mock.patch.object(agent_mcp_tools.urllib.request, "urlopen",
                               side_effect=replies):
            with self.assertRaises(RuntimeError):
                list_tools(URL, None)

    def test_list_tools_names_the_server_on_an_error(self):
        error = FakeResponse('{"error": {"message": "bad session"}}')
        replies = [FakeResponse("{}"), FakeResponse(""), error]
        with mock.patch.object(agent_mcp_tools.urllib.request, "urlopen",
                               side_effect=replies):
            with self.assertRaisesRegex(RuntimeError, "mcp.test"):
                list_tools(URL, None)


if __name__ == "__main__":
    unittest.main()
