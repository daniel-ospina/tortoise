# Set Up Tortoise in Your Agent Harness

> Follow these instructions to connect your coding or AI agent **harness** to Tortoise over MCP. This is the single live Tortoise setup guide — read it once during setup (it is not an installed skill). The legacy `https://app.premiselabs.co/skills/tortoise-onboarding/SKILL.md` URL redirects here permanently (`301`).

## Security Rules (Read First)

1. **Never pass secrets through the LLM.** Never ask the user to paste an API key, password, or third-party OAuth token into chat.
2. **Prefer OAuth 2.1 when the harness supports it.** Hand the user the browser sign-in flow so no static API key is created or handled.
3. **Password-manager-first for keyed harnesses.** When a harness requires `TORTOISE_API_KEY`, ask the user to create a key in the dashboard (`https://app.premiselabs.co`), store it in their password manager (e.g. 1Password) or preferred secret store, and expose it to the harness as `TORTOISE_API_KEY` (for example via secret-store environment injection). Do **not** append raw keys to `~/.zshrc`/`~/.bashrc` unless the user explicitly asks, and never write literal keys into committed project files (`.mcp.json`, `.cursor/mcp.json`, `.agents/mcp_config.json`).
4. **Browser handoff for third-party sources.** To connect external sources (such as GitHub), send the user to `https://app.premiselabs.co` to authorize in their browser.
5. **Keep MCP-only separate from optional local installs.** Connecting over hosted MCP installs **zero** local CLIs, skills, or capture hooks. Only install the local CLI (`tortoise-graph`), skills, or session-capture hooks if the user explicitly opts in.

## Canonical Endpoints

- **Hosted MCP URL:** `https://api.premiselabs.co/mcp` (Streamable HTTP; use `"type": "http"` in configs that require a transport type — never `"streamable-http"`)
- **OAuth 2.1 Discovery:** `https://api.premiselabs.co/.well-known/oauth-protected-resource/mcp` and `https://api.premiselabs.co/.well-known/oauth-authorization-server/mcp`
- **Dashboard (sign-in, organizations, API keys, connectors):** `https://app.premiselabs.co`
- **Machine-readable discovery:** `https://premiselabs.co/.well-known/mcp.json`

## 1. Identify Your Harness & Connect (MCP-Only Default)

Pick the section for the **harness** you are running in.

### Antigravity (App, IDE, CLI — OAuth-First)

Antigravity connects over OAuth 2.1 + PKCE with **no API key, no local CLI, and no hooks required**.

Add `mcpServers.tortoise` to the global config at `~/.gemini/config/mcp_config.json` (merge into existing JSON; do not overwrite other servers):

```json
{
  "mcpServers": {
    "tortoise": {
      "url": "https://api.premiselabs.co/mcp"
    }
  }
}
```

Or in Antigravity CLI:

```bash
agy mcp add --type http tortoise https://api.premiselabs.co/mcp
```

Then ask the user to restart Antigravity (or start a new conversation) and complete OAuth in **Plugins -> Installed -> MCP Servers -> Authenticate** (labeled **Customizations** in earlier releases; switch **Settings -> General -> Interface Layout** to **Software Engineering** if MCP Servers is hidden) (or `/mcp` in Antigravity CLI): sign in to Tortoise, pick their Organization, and click **Authorize** (Antigravity may prompt to paste the authorization code back into Antigravity).

Note: Antigravity lazy-loads MCP tools by default; invoke them via `call_mcp_tool` with `ServerName: "tortoise"`.

### Claude Code

MCP-only (OAuth automatic; no local plugin, skills, or hooks):

```bash
claude mcp add --transport http tortoise https://api.premiselabs.co/mcp
```

If the user prefers a static API key instead of OAuth, have them supply `TORTOISE_API_KEY` from their password manager / secret store and use `--header 'Authorization: Bearer ${TORTOISE_API_KEY}'` (single-quoted when using `--scope project` so the literal key is never written into `.mcp.json`).

Tell the user when to restart Claude Code (or run `/mcp` to authenticate/approve). Optional plugin install (skills + opt-in capture hooks) lives in section 3.

### Codex (CLI & Desktop — OAuth-First)

Codex CLI and Codex Desktop connect over OAuth 2.1 with **no API key, no local CLI, and no hooks required**.

In Codex CLI:

```bash
codex mcp add tortoise --url https://api.premiselabs.co/mcp
codex mcp login tortoise
```

For Codex Desktop (no terminal), add or update `[mcp_servers.tortoise]` in `~/.codex/config.toml` with `url = "https://api.premiselabs.co/mcp"` (remove any `bearer_token_env_var` or `Authorization` header so Codex uses OAuth), then restart Codex Desktop and open **Settings → MCP Servers → Tortoise → Authenticate** (or type `/mcp login tortoise`). Sign in to Tortoise, pick your Organization, and click **Authorize**.

On Windows, if credential-store errors appear, add `mcp_oauth_credentials_store = "file"` to `~/.codex/config.toml` and retry.

If you prefer a static API key instead of OAuth, store it in your password manager / secret store, launch Codex with `TORTOISE_API_KEY` injected into the environment, and pass `--bearer-token-env-var TORTOISE_API_KEY` (or set `bearer_token_env_var = "TORTOISE_API_KEY"` in `~/.codex/config.toml`).

### Cursor

Create or merge `.cursor/mcp.json` (project scope, safe to commit — never put a literal key in this file):

```json
{
  "mcpServers": {
    "tortoise": {
      "url": "https://api.premiselabs.co/mcp"
    }
  }
}
```

Cursor discovers OAuth 2.1 automatically. If using an API key instead, add `"headers": { "Authorization": "Bearer ${env:TORTOISE_API_KEY}" }` and have the user inject `TORTOISE_API_KEY` via their password manager / secret store. Ask the user to restart Cursor.

### Hermes (OAuth-first)

Add the `mcp_servers.tortoise` entry to `$HERMES_HOME/config.yaml` (default `~/.hermes/config.yaml`; merge into existing YAML, do not overwrite other servers). No API key is needed:

```yaml
mcp_servers:
  tortoise:
    url: "https://api.premiselabs.co/mcp"
    auth: oauth
```

Ask the user to start a new Hermes session and complete the browser OAuth sign-in. The local capture plugin is optional and lives in section 3.

### Pi (OAuth-first)

Add `mcpServers.tortoise` to `~/.pi/agent/mcp.json` (user scope; a `.pi/mcp.json` project entry is read only after project trust is granted). No API key is needed:

```json
{
  "mcpServers": {
    "tortoise": {
      "url": "https://api.premiselabs.co/mcp",
      "exposure": "direct"
    }
  }
}
```

Then ask the user to run `pi mcp login tortoise` (or `/mcp login tortoise`) to complete the browser OAuth flow, or `pi mcp list` to verify. If the user prefers a static key instead of OAuth, use the opt-in local installer covered in section 3 (it resolves `TORTOISE_API_KEY` from the launching environment and writes no key into config).

### Claude Desktop, Claude Web, ChatGPT & Grok Bot (Cloud Connectors — OAuth)

These harnesses run without a local filesystem or shell. Guide the human to add Tortoise as a custom MCP server / connector in the client UI (never request or paste an API key, `tt_…`/`tk_…` token, or `Authorization: Bearer` header):

- **Name:** `Tortoise`
- **Server URL:** `https://api.premiselabs.co/mcp`
- **Authentication:** `OAuth`

Client-specific paths:

- **ChatGPT:** Open `chatgpt.com/plugins` → **Add** → **Add custom MCP server**, fill in the fields above, tick **I understand and want to continue** → **Create as a plugin**, then open `chatgpt.com/settings/plugins-settings` → **Tortoise** → **View details** → **Connect** → confirm **Connect Tortoise**, sign in, pick the Organization you are onboarding (the consent page names it, or asks you to choose when your account can use more than one), and click **Authorize**. Reference guide: <https://premiselabs.co/docs#chatgpt>.
- **Grok Bot:** Open `grok.com/connectors` → **New Connector** → **Custom**, fill in the fields above, sign in, pick your Organization, and click **Authorize**. Connectors apply account-wide across your Grok Bots and support interactive MCP Apps (`ui://`). Reference guide: <https://premiselabs.co/docs#grokbot>.
- **Claude Desktop & Claude Web:** Add a custom connector with the fields above, sign in at the browser window, select your Organization, and click **Authorize**.

## 2. Verify the Connection

After restarting the harness and completing OAuth (or injecting `TORTOISE_API_KEY`), verify with the registered MCP tools:

1. Call `tortoise_read_tool(name="graph_overview", arguments={"section": "graphs"})` to confirm the active Organization / graph before writing anything.
2. Call `tortoise_read_tool(name="graph_overview", arguments={"section": "summary"})` to confirm reachability.
3. Optionally confirm write access by filing a first memory: `tortoise_admin_tool(name="create_entity", arguments={"type": "point", "name": "my first memory"})`.

## 3. Optional Local Add-Ons (Opt-In Only)

Only run these if the user explicitly asks for local skills, CLI tooling, or session capture:

- **Claude Code plugin** (OAuth MCP + skills + opt-in capture hooks):

  ```bash
  claude plugin marketplace add daniel-ospina/tortoise
  claude plugin install tortoise@premise-labs
  ```

  (Or inside Claude Code: `/plugin marketplace add daniel-ospina/tortoise` then `/plugin install tortoise@premise-labs`. Session capture stays OFF unless the user also installs the CLI and sets `TORTOISE_CAPTURE=1`.)
- **Hermes capture plugin:** `tortoise install hermes` installs the local `tortoise-volunteer` plugin and merges the `mcp_servers.tortoise` entry.
- **Pi local installer:** `tortoise onboard --harness pi` writes the MCP bridge entry (reads `TORTOISE_API_KEY` from the launching environment — no key in config), installs capture/recall hooks, and adds a `tortoise:mcp-first` block to `AGENTS.md`. It is an opt-in local install, not part of MCP-only setup.
- **Reusable skills** (`how-to-use-tortoise`, `tortoise-decide`):

  ```bash
  curl -fsSL https://app.premiselabs.co/install-tortoise-skills.sh | bash -s -- --harness <claude|codex|cursor|pi|hermes|antigravity>
  ```

- **Local CLI & opt-in capture hooks:** Install `uv tool install tortoise-graph`. Capture stays OFF until the user explicitly sets `TORTOISE_CAPTURE=1` in the harness launch environment.

## 4. Self-Hosted Option (Docker Compose)

To run Tortoise on your own machine or server (multi-writer daemon + FalkorDB sidecar):

```bash
git clone https://github.com/daniel-ospina/tortoise.git && cd tortoise
docker compose up -d
```

Point any harness above at `http://localhost:8000/mcp` instead of `https://api.premiselabs.co/mcp`. Full self-hosted guide: `https://github.com/daniel-ospina/tortoise/blob/main/docs/quickstart-selfhosted.md`.

## More Resources

- Concise agent overview: `https://premiselabs.co/llms.txt`
- Full tool & ontology reference: `https://premiselabs.co/llms-full.txt`
- Machine-readable MCP discovery: `https://premiselabs.co/.well-known/mcp.json`
- Docs: `https://premiselabs.co/tortoise/docs`
