# Claude planner profiles

`orchestrator.md.in` and `planners.json` are the single source for the six
`orchestrator-{astra,deepseek,glimmer,mistral5,qwen,sonnet}.md` agent
definitions. `planners.json` holds the shared tool list once (`tools`) and, per
planner, only its model, description, `Agent(...)` list, intro, workers and
delegation; the shared routing and ask-gemini paragraphs live once in the
template. `render.py` picks the notebook wording per target.

Render (writes only the six files in the output directory):

```sh
# Host
python3 stack/claude-profiles/render.py host ~/.claude/agents

# code-server (its /config is ~/containers/code-server/config on the host)
python3 stack/claude-profiles/render.py code-server \
  ~/containers/code-server/config/.claude/agents
```

Check that an installed set is up to date without writing:

```sh
python3 stack/claude-profiles/render.py host ~/.claude/agents --check
python3 stack/claude-profiles/render.py code-server \
  ~/containers/code-server/config/.claude/agents --check
```

Permissions for the tools are handled separately; rendering does not
grant them.
