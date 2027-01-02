#!/usr/bin/env python3
"""Give LibreChat agents working MCP tools without overloading them.

A `sys__server__sys_mcp_<server>` entry only pins a server in the agent
editor: LibreChat's tool loader skips it, so the agent gets none of the
server's tools. `sys__all__sys_mcp_<server>` loads all of them. For each
agent this script:

1. adds the "all tools" entry for pinned servers in EXPAND that have no
   tool selected. filesystem, shell and github are never expanded this
   way: an orchestrator's filesystem selection is read-only on purpose,
   shell runs commands, and github has 29 tools nobody selected. Note
   that these, which can change things, are expanded:
   jupyter (runs code as the host user),
   homeassistant (controls devices),
   grafana (edits dashboards and alerts),
   zabbix (edits monitoring),
   gitlab (changes projects),
   jenkins (edits and runs jobs);
2. gives the implementers read-write filesystem access, so they can
   write files and return paths to the orchestrator that delegated to
   them (orchestrators keep their read-only filesystem tools);
3. removes the servers in DELEGATED from orchestrators and
   implementers, which hand that work to the Ops Assistant and
   Repos & CI agents they list as subagents. The orchestrators lose
   those in LIVE_DATA too, which their Live Data subagent has;
4. gives the servers in HOST_CODE, which run code on the host, to the
   implementers and takes them from the orchestrators, which plan and
   hand that work over. The orchestrators lose shell too, which runs
   commands in LibreChat's container;
5. gives the orchestrators the mail server, unless some of its tools
   are selected already. The Mail agent is not one of their subagents:
   3D Print has that place;
6. marks every tool of the servers in DEFER as deferred: the agent
   gets one tool-search tool and loads them on demand. Home Assistant
   (67 tools), the ops servers (over 140) and those in DEV (gitlab
   alone has 53) would otherwise push an agent past the 128 tools
   OpenAI-style APIs accept in one request.
   Deferral is stored per tool name: re-run after a deferred server
   gains tools, or the new ones load up front.

Run from the repository root: `python3 stack/librechat/agent_mcp_tools.py`.
Before changing anything it saves an EJSON backup of the agents under
BACKUP_DIR and prints the restore command; a restore also discards
agent edits made since. A second run changes nothing.
"""
import json
import os
import subprocess
import sys
import time
import urllib.request

PIN = "sys__server__sys_mcp_"
ALL = "sys__all__sys_mcp_"
OPS = ("grafana", "kubernetes", "slurm", "zabbix", "portainer",
       "elasticsearch", "mlflow", "minio")
DEV = (
    "gitlab",
    "jenkins",
)
EXPAND = ("drawio", "jupyter", "homeassistant", "brave-search",
          "kagi", "firecrawl", "flights", "office", "stocks",
          "weather") + OPS + DEV
DEFER = ("homeassistant", "jupyter") + OPS + DEV
DELEGATED = ("homeassistant", "github") + OPS + DEV
HOST_CODE = ("jupyter", "tmux", "emacs")
LIVE_DATA = ("flights", "stocks", "weather")
ORCHESTRATORS = {
    "agent_ew_9LtgbQcQj8DdmrgPdP": "Mistral 5 Orchestrator",
    "agent_dHBQk5IXAyMXvWUj3rtqz": "Gemini Orchestrator",
    "agent_87lBCC_B3BQkWQuA-EXdw": "Qwen4 Orchestrator",
    "agent_Q0BKWovVyN4CW9H20TcV-": "Astra Orchestrator",
    "agent_gLm15OrcH4090wRn3Ys8Ub": "Glimmer Orchestrator",
    "agent_Ayd-2Top8x32Og9MwLxY9": "Orchestrator Sonnet",
    "agent_aybgrnPzGy2o_wwzvNhSb": "Opus Orchestrator",
    "agent_dEePsEeKOrcHwRn3Ys8Ub": "DeepSeek Orchestrator",
}
IMPLEMENTERS = {
    "agent_0xxxow83sEf38S-oaweGj": "Gemini Implementer",
    "agent_ywQLHBgCnuqi0kDurJsgT": "Qwen3 Implementer",
    "agent_RPZbDo8gnN_1uOfsK4SxD": "Qwen4 Implementer",
    "agent_gLm15ImpL4090xKq7Zt2Va": "Glimmer Implementer",
    "agent_h0mKZczNQzMXYUKRY-hSs": "Sonnet Implementer",
    "agent_mIstRaL5ImpLxKq7Zt2Va": "Mistral 5 Implementer",
    "agent_dEePsEeKImpLxKq7Zt2Va": "DeepSeek Implementer",
}
BACKUP_DIR = os.path.expanduser("~/containers/librechat/backups")
GATEWAY = "http://172.17.0.1"  # host ports bound to the docker bridge
# server -> (URL reachable from the host, stack/.env token variable)
ENDPOINTS = {
    "homeassistant": ("http://127.0.0.1:8123/api/mcp", "HA_MCP_TOKEN"),
    "jupyter": (GATEWAY + ":18106/mcp", "OPS_JUPYTER_MCP_TOKEN"),
    "grafana": ("http://127.0.0.1:18102/mcp", None),
    "kubernetes": ("http://127.0.0.1:18103/mcp", None),
    "minio": ("http://127.0.0.1:18104/mcp", None),
    "slurm": (GATEWAY + ":18101/mcp", None),
    "zabbix": (GATEWAY + ":18100/servers/zabbix/mcp", None),
    "portainer": (GATEWAY + ":18100/servers/portainer/mcp", None),
    "elasticsearch": (GATEWAY + ":18100/servers/elasticsearch/mcp", None),
    "mlflow": (GATEWAY + ":18100/servers/mlflow/mcp", None),
    "gitlab": ("http://127.0.0.1:18107/mcp", "GITLAB_MCP_TOKEN"),
    # Lists its tools without a login.
    "jenkins": ("http://127.0.0.1:18108/mcp", None),
}


def servers_of(tools):
    """Every MCP server an agent's tool entries refer to."""
    return {tool.rsplit("_mcp_", 1)[1] for tool in tools
            if "_mcp_" in tool}


def has_tools(tools, server):
    """Whether the agent loads at least one tool of the server."""
    return ALL + server in tools or any(
        not tool.startswith("sys__") and tool.endswith("_mcp_" + server)
        for tool in tools)


def plan(agent, deferred):
    """Return the agent's new (tools, tool_options).

    deferred maps each server in DEFER to its tool names.
    """
    tools = list(agent.get("tools") or [])
    options = dict(agent.get("tool_options") or {})
    agent_id = agent["id"]

    def add(server):
        for entry in (PIN + server, ALL + server):
            if entry not in tools:
                tools.append(entry)

    for server in EXPAND:
        if PIN + server in tools and not has_tools(tools, server):
            tools.append(ALL + server)
    if agent_id in IMPLEMENTERS:
        for server in ("filesystem",) + HOST_CODE:
            add(server)
    if agent_id in ORCHESTRATORS:
        if not has_tools(tools, "mail"):
            add("mail")
    if agent_id in ORCHESTRATORS or agent_id in IMPLEMENTERS:
        dropped = DELEGATED
        if agent_id in ORCHESTRATORS:
            dropped += HOST_CODE + LIVE_DATA + ("shell",)
        tools = [tool for tool in tools
                 if tool.rsplit("_mcp_", 1)[-1] not in dropped]
        options = {key: value for key, value in options.items()
                   if key.rsplit("_mcp_", 1)[-1] not in dropped}
    attached = servers_of(tools)
    for server, names in deferred.items():
        if server not in attached:
            continue
        for name in names:
            key = name + "_mcp_" + server
            options[key] = dict(options.get(key) or {}, defer_loading=True)
    return tools, options


def post(url, headers, body, session=None):
    """POST one JSON-RPC message; return (reply or None, session id)."""
    headers = dict(headers, **{
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream"})
    if session:
        headers["Mcp-Session-Id"] = session
    req = urllib.request.Request(url, json.dumps(body).encode(), headers)
    with urllib.request.urlopen(req, timeout=60) as resp:
        session = resp.headers.get("Mcp-Session-Id", session)
        text = resp.read().decode()
    if "id" not in body or not text.strip():
        return None, session
    if resp.headers.get_content_type() == "text/event-stream":
        data = [line[5:] for line in text.splitlines()
                if line.startswith("data:")]
        text = data[-1]
    return json.loads(text), session


def list_tools(url, token):
    """Names of the tools an MCP server offers (streamable HTTP)."""
    headers = {"Authorization": "Bearer " + token} if token else {}
    _, session = post(url, headers, {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                   "clientInfo": {"name": "agent-mcp-tools",
                                  "version": "1"}}})
    post(url, headers, {"jsonrpc": "2.0",
                        "method": "notifications/initialized"}, session)
    names, cursor = [], None
    while True:
        params = {"cursor": cursor} if cursor else {}
        reply, _ = post(url, headers, {"jsonrpc": "2.0", "id": 2,
                                       "method": "tools/list",
                                       "params": params}, session)
        if "result" not in reply:
            raise RuntimeError("%s: %s" % (url, reply.get("error")))
        names += [tool["name"] for tool in reply["result"]["tools"]]
        cursor = reply["result"].get("nextCursor")
        if not cursor:
            break
    if not names:
        raise RuntimeError("%s lists no tools" % url)
    return names


def mongo(script):
    """Run a mongosh script on LibreChat's database; return stdout."""
    return subprocess.run(
        ["docker", "exec", "librechat-mongodb", "mongosh", "--quiet",
         "LibreChat", "--eval", script],
        capture_output=True, text=True, check=True).stdout


def env_tokens(path="stack/.env"):
    tokens = {}
    with open(path) as env:
        for line in env:
            name, sep, value = line.strip().partition("=")
            if sep:
                tokens[name] = value
    return tokens


def main():
    tokens = env_tokens()
    deferred = {}
    for server in DEFER:
        url, var = ENDPOINTS[server]
        deferred[server] = list_tools(url, tokens[var] if var else None)
    agents = json.loads(mongo(
        "JSON.stringify(db.agents.find({}, {id: 1, name: 1, tools: 1,"
        " tool_options: 1}).toArray())"))
    found = {agent["id"] for agent in agents}
    for agent_id, name in {**ORCHESTRATORS, **IMPLEMENTERS}.items():
        if agent_id not in found:
            print("warning: no agent %s (%s)" % (agent_id, name))
    changes = []
    for agent in agents:
        tools, options = plan(agent, deferred)
        if (tools == agent.get("tools")
                and options == (agent.get("tool_options") or {})):
            print("%s: unchanged" % agent["name"])
        else:
            changes.append((agent, tools, options))
    if not changes:
        return
    os.makedirs(BACKUP_DIR, exist_ok=True)
    backup = os.path.join(BACKUP_DIR, "agents-%s.ejson"
                          % time.strftime("%Y%m%d-%H%M%S"))
    with open(backup, "w") as out:
        out.write(mongo("EJSON.stringify(db.agents.find({}).toArray(),"
                        " {relaxed: false})"))
    for agent, tools, options in changes:
        servers = sorted(servers_of(tools))
        update = {"tools": tools, "tool_options": options,
                  "mcpServerNames": servers}
        mongo("db.agents.updateOne({id: %s}, {$set: %s})"
              % (json.dumps(agent["id"]), json.dumps(update)))
        before = agent.get("tools") or []
        added = [tool for tool in tools if tool not in before]
        deferred_count = sum(1 for option in options.values()
                             if option.get("defer_loading"))
        print("%s: added %s; %d tools deferred"
              % (agent["name"], ", ".join(added) or "nothing",
                 deferred_count))
    print("Backup: %s. To restore every agent from it:" % backup)
    print("  docker cp %s librechat-mongodb:/tmp/agents.ejson" % backup)
    print("  docker exec librechat-mongodb mongosh --quiet LibreChat"
          " --eval 'EJSON.parse(require(\"fs\").readFileSync("
          "\"/tmp/agents.ejson\", \"utf8\")).forEach(d =>"
          " db.agents.replaceOne({_id: d._id}, d))'")


if __name__ == "__main__":
    sys.exit(main())
