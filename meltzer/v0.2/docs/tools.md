# Tools

The model can call:

- `exec_command` and `write_stdin`: run a command with `bash -c`, and send input
  to one that keeps running between calls. See [interactive processes](exec.md).
  Offered when `features.unified_exec` is true (the default).
- `shell`: run a command with `bash -c`. Optional `workdir`, `background` (start
  and return at once; output goes to a log file under `~/.meltzer/logs/`),
  `escalate` with a `justification` (ask to run outside the sandbox). Offered
  instead of `exec_command` and `write_stdin` when `features.unified_exec` is
  false.
- `apply_patch`: add, update, move or delete files with a patch. A patch is
  applied completely or not at all.
- `update_plan`: keep a checklist of steps for the current task.
- `spawn_agent`: hand a self-contained task to a subagent and get its final
  message, or start it with `background` and use `send_input`, `wait` and
  `close_agent`. See [subagents](agents.md).
- `request_permissions`: ask for network access or write access to more paths
  for the commands that follow. Offered when `features.request_permissions_tool`
  is true (the default is false). See [permissions](permissions.md).
- `request_user_input`: ask you one to three short questions, each with a few
  options. You pick an option or type your own answer, and the answers go back
  to the model. Only the main session of an interactive run has it.
- `web_search`: search the web through a search service you configure. Only
  registered when set up. See [web search](web-search.md).
- `image_gen`: generate or edit an image. Only registered when an image model
  is set. See [image generation](images.md).
- `get_context_remaining`: report how many tokens are left in the context window.
  See [Context remaining](#context-remaining).

Tools of [MCP servers](mcp.md) are offered as `mcp__<server>__<tool>`.

A turn ends when the model answers without calling a tool, after
`max_turn_steps` model requests, or when automatic review interrupts it (see
[approvals](approvals.md#denials-in-a-turn)).

## Environment at session start

When a session starts, meltzer adds an environment description to the
conversation: the session directory, sandbox mode, network access in the
sandbox and the writable directories. It is added
again when one of these changes, for example when a grant from
`request_permissions` starts or ends.

## Commands you run with `!cmd`

In an interactive session, a prompt that starts with `!` runs the rest as a
shell command: `bash -c` in the session directory, as you, outside the sandbox.
meltzer shows the output and the exit code and adds the command and its output
to the conversation, so the model sees them in its next turn. No model turn
starts. `!` alone shows the usage. `meltzer exec` has no `!` commands.

## Context remaining

The `get_context_remaining` tool reports how many tokens are left in the
model's context window: `model_context_window` minus the prompt tokens of the
last model response, as reported by the provider. It is always registered.
When no response has reported token usage yet, the tool says that the count
is unknown.

| Key | Default | Meaning |
|---|---|---|
| `model_context_window` | `400000` | context window of the model, in tokens |

## Compaction

When a model response uses at least the compaction limit, meltzer compacts
the conversation before the next model request: it asks the model for a
summary of the work so far, then replaces the conversation with your
messages (the most recent ones, up to about 20,000 tokens) and the summary.
`AGENTS.md` instructions are kept. The limit is
`model_auto_compact_token_limit`, capped at 90% of `model_context_window`
(360,000 tokens with the default context window). `PreCompact` and
`PostCompact` [hooks](hooks.md) run before and after a compaction.

| Key | Default | Meaning |
|---|---|---|
| `model_auto_compact_token_limit` | unset | tokens of a model response that start a compaction |
