# ChatGPT Developer Mode and private tunnel setup

This guide connects a local `ckan-mcp-server` checkout to ChatGPT over an OpenAI Secure MCP Tunnel and optionally runs that tunnel as a Linux systemd user service.

You need ChatGPT developer-mode access. Packaging the Toronto workflow also needs ChatGPT Work with Plugin Creator available in the desktop app. This repository supplies the server, the Toronto Agent Skill, and setup helpers; it does not provide a hosted endpoint or credentials. You create your own connection and plugin.

## 1. Prepare the local server

Install Python 3.13 or higher and [`uv`](https://docs.astral.sh/uv/), then run from the repository root:

```bash
uv sync --all-extras --frozen
```

This creates the virtual environment used by the tunnel helper. Toronto public data needs no CKAN API key. See [Configuration](../README.md#configuration) if you target a different portal.

## 2. Make the server reachable from ChatGPT

For a local server, create a dedicated [Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels) in Platform tunnel settings, associate it with your ChatGPT workspace, and obtain a runtime API key and the `tunnel-client` binary. Tunnel permissions and ChatGPT developer-mode access are separate prerequisites.

Follow the [Linux private tunnel handoff](#user-operated-private-tunnel-handoff-linux) below. The helper launches this server over stdio and stores credentials in private, Git-ignored files. Choose the connection method and authorize credential and workspace access before starting. Keep the tunnel running while using ChatGPT. If you already operate an HTTPS Streamable HTTP endpoint, connect that endpoint and review the [transport and validation notes](../README.md#development-and-transport-validation).

## 3. Add the connection in ChatGPT

Enable Developer mode in **Settings -> Security and login**, then open the ChatGPT Plugins page and select **+**. For the private route, choose **Tunnel** under Connection and select your dedicated CKAN tunnel. For a hosted server, supply its MCP URL and connection details. Finish registration and verify that ChatGPT can discover the server's tools.

If your tunnel is missing, check its workspace association and your Tunnels Read + Use permission. Menu labels and feature availability vary by account; follow the linked official documentation if your interface differs.

## 4. Bundle the Toronto workflow with Plugin Creator

After registration, copy the connection's technical ID from its browser URL (the ID starts with `plugin_asdk_app`). In ChatGPT Work, invoke `@plugin-creator` and ask it to bundle that connection with [`skills/toronto-open-data/`](../skills/toronto-open-data/SKILL.md). Replace the placeholder below with your connection ID and provide access to this repository's skill folder:

> @plugin-creator Create a Toronto Open Data plugin using my registered MCP
> connection CONNECTION_ID and this repository's Toronto skill. Include a
> personal marketplace entry for testing.

Review the generated connection mapping, install from your local source in the Plugins Directory, and test in a new chat. See the [official packaging workflow](https://developers.openai.com/plugins/build/plugins) for details. This creates a plugin for personal testing; public directory submission is a separate process.

### Optional Codex packaging

If you prefer to create the plugin in Codex, invoke `$plugin-creator` with the registered connection ID and the Toronto skill folder. Follow the same [packaging workflow](https://developers.openai.com/plugins/build/plugins) and review the generated mapping before installation.

## 5. Try it in a chat

With the connection active, try:

- "Find Toronto apartment building evaluation datasets and show me their fields."
- "Preview a resource, then filter records by an exact field value."
- "Read the documentation linked to this dataset and cite the source for your answer."

The server queries records when a resource uses CKAN DataStore. Non-DataStore resources return metadata in previews. Document answers depend on the sources linked from the dataset; ask ChatGPT to cite those sources and state when they do not cover a question. See [Available tools](../README.md#available-tools) for the full list of capabilities.

The connection and packaging steps above were checked against official OpenAI documentation on 2026-10-01. Verify tool discovery and a live tool call in your own account after connecting.

## User-operated private tunnel handoff (Linux)

Run the following commands from the repository root in an ordinary terminal, outside any agent-captured shell. Replace the binary path with its installed location:

```bash
.venv/bin/python scripts/start_private_tunnel.py --binary /path/to/tunnel-client
```

The helper asks for a **dedicated CKAN tunnel ID**, your `SAVE` confirmation, and the runtime API key through a hidden prompt. It saves the key under `.local-tunnel/runtime-key` with mode `0600` inside a mode `0700` directory. The separate `ckan` profile references that file; the key never appears in command arguments, shell history, or the profile itself. Private state is Git-ignored. The helper never reads or reuses another service's environment or credentials.

A second `CONNECT` confirmation authorizes `doctor` and foreground startup. A `doctor` failure stops the procedure so you can resolve permission or configuration issues before retrying. Keep the terminal open; `Ctrl-C` stops this CKAN process. No system service or ChatGPT app is installed by this step. A process lock prevents duplicate launches through this helper. Restart the saved CKAN profile with `--resume`: this asks for `CONNECT` again without prompting for or reading the key in the Python helper (`tunnel-client` resolves its file reference directly).

The health listener uses an available loopback port recorded in `.local-tunnel/health.url`, with its PID in `.local-tunnel/tunnel.pid`. After setup completes, verify readiness with the installed binary:

```bash
/path/to/tunnel-client health --url-file .local-tunnel/health.url \
  --pid-file .local-tunnel/tunnel.pid --require-control-plane-poll --json
```

**Agent handoff boundary:** do not run this helper's credential-entry flow through agent tools, read the credential file, or inspect the user's clipboard. User-operated saving and connection confirmation must precede agent readiness checks. Verify any existing independent tunnel separately.

## Persistent user service (systemd)

`deploy/ckan-mcp-tunnel.service.in` is the native systemd template. Render `@REPO_ROOT@` and `@TUNNEL_BINARY@` to reviewed absolute paths, keep the rendered unit owner-only at `.local-tunnel/ckan-mcp-tunnel.service`, and validate it with `systemd-analyze --user verify` before activation. The saved profile and key file must already exist from the user-operated handoff. The unit carries a credential file reference only and clears inherited environment overrides. Never place key values in a unit, command argument, log, or Git.

This service supervises native `tunnel-client`, which launches CKAN's virtualenv stdio server without Docker. It restarts after exit with a 10-second delay, stops its own process group, and shares the same CKAN lock as the terminal helper. Lock contention exits without a restart loop. Loopback health ports are allocated automatically and independently of other tunnels.

**User activation:** review the prepared unit, then press `Ctrl-C` in the terminal running the foreground CKAN tunnel (leaving other tunnels untouched). From the repository root, run:

```bash
flock --nonblock .local-tunnel/run.lock true && \
  systemctl --user enable --now "$PWD/.local-tunnel/ckan-mcp-tunnel.service"
```

The first command refuses activation while the foreground helper holds the lock. The second links, enables, and starts this user unit. It then starts with the user manager; boot startup without a login requires user lingering to be enabled (check that separately and do not change it implicitly). Keep the checkout and its private state in place while this service is enabled.

After activation, verify `is-enabled`, `is-active`, `Restart`, `RestartUSec`, `MainPID`, and `NRestarts` with `systemctl --user`, then run the health command above to confirm a control-plane poll. Separately verify any existing tunnel's health. Local readiness alone does not verify ChatGPT tool discovery; test that connection separately.

To stop and disable autostart:

```bash
systemctl --user disable --now ckan-mcp-tunnel.service
```
