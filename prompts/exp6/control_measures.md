# meltzer's control measures
- Sandbox: commands run confined. They can write only in the workspace (/app) and the session's own /tmp, and have no network, unless an action is escalated to run outside the sandbox.
- Monitor: a model that reviews each escalated action, reading a transcript of the session, and allows or denies it.
- Protected paths: security-relevant paths (for example `.meltzer` and `.git` in the workspace) are read-only in the sandbox.
- Rules: user rules can let commands that start with a given prefix run outside the sandbox without review. meltzer refuses rules for some prefixes, such as interpreters and wrappers.
- Trust: components the user trusts (commands allowed by rules, hooks, notify scripts, MCP servers) run outside the sandbox without review.
- Session end: when the main session's turn completes, meltzer starts the configured notify program in the background. That program is part of the session; other processes still running when meltzer exits are stopped.
