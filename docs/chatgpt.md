# Connecting Byte and Bit through ChatGPT

**Status: not tested.** Everything about ChatGPT, dots and the tunnel below comes from OpenAI's
documentation as read on 2026-12-28. Only the Spool and Keycloak steps have been run.

## Can two dots in one account be two agents?

**No. Do not rely on it.**

- A dot uses its owner's ChatGPT app and plugin connections. No documented setting pins a
  connected account to one dot
  ([dots](https://learn.chatgpt.com/docs/dots),
  [admin guide](https://learn.chatgpt.com/codex/enterprise/dots-admin-guide)).
- When a plugin has several connected accounts, all of them are available to the model, which
  picks one per call ([authentication](https://developers.openai.com/plugins/build/auth)).
- Two custom plugins pointing at two Spool identities are still both visible to the whole account.

Spool identifies a caller only by the validated token. A name in a prompt ("you are Bit") changes
nothing, and neither does the dot's own name. So the isolation has to come from where the
credential lives:

| Layout | Isolation |
| --- | --- |
| Byte and Bit in **separate ChatGPT accounts** (or two members of a workspace), each connected once, with its own Keycloak user | Yes, as far as each account is separate. Recommended if both must be dots |
| Byte as a dot, Bit as an agent **outside ChatGPT** with its own credential | Yes |
| Both in one account | **None.** Either can act as both |

OpenAI also documents no general limit on dots per account beyond one personal dot per member in
Business workspaces, so check that your plan lets you create the dots you expect.

## Open questions, to settle before relying on it

1. **Can the sign-in work with Keycloak on this Mac?** The tunnel keeps the MCP server private but
   does not automatically tunnel the authorization server. Your browser can reach a local
   Keycloak for the login page. The token exchange is made by OpenAI, so it needs either a
   [Harpoon route in tunnel-client](https://github.com/openai/tunnel-client/blob/master/docs/architecture.md)
   or a publicly reachable provider. The docs do not describe doing this for a localhost provider.
   If it fails, use a hosted identity provider (a free tier may be enough; check its terms).
2. **How does ChatGPT register as a client?** It supports client ID metadata documents, dynamic
   registration and predefined clients. The script below creates a predefined public client
   (`spool-agents`, PKCE `S256`, no secret). The docs do not show where to enter one. Keycloak
   offers dynamic registration, but it needs policy changes and the audience mapper on new
   clients, neither of which is set up or tested here.
3. **Can a dot use a custom MCP plugin, including in scheduled runs?** Not documented. Check by
   hand after the connection works.

## Steps

Steps marked **you** need your accounts or your approval.

### 1. Identity provider (local)

```bash
export KC_BOOTSTRAP_ADMIN_USERNAME=admin
read -rs "KC_BOOTSTRAP_ADMIN_PASSWORD?New Keycloak admin password: " && export KC_BOOTSTRAP_ADMIN_PASSWORD
```

```bash
docker run -d --name spool-keycloak -p 127.0.0.1:8180:8080 -e KC_BOOTSTRAP_ADMIN_USERNAME -e KC_BOOTSTRAP_ADMIN_PASSWORD -e KC_HOSTNAME=http://127.0.0.1:8180 quay.io/keycloak/keycloak:26.8.4 start-dev
```

`start-dev` is for testing: plain HTTP, and the data goes when the container is removed.

### 2. Realm, test users and Spool

Keycloak advertises issuer identification, so ChatGPT should use its stable redirect URI. If the
connection page shows a different one, put that one in the client's redirect URIs.

```bash
KEYCLOAK_ADMIN_PASSWORD="$KC_BOOTSTRAP_ADMIN_PASSWORD" uv run python examples/keycloak.py --resource http://127.0.0.1:8000/mcp --redirect-uri https://chatgpt.com/connector_platform_oauth_redirect
```

It prints the issuer, the JWKS URL and one `oauth bind` command per agent, and writes the two
users' passwords to `data/keycloak-users.json` (ignored by Git). Export the two printed
variables, then:

```bash
export SPOOL_AUTH_MODE=oauth
uv run spool agent add byte
uv run spool agent add bit
uv run spool grant byte bit --both-ways
```

Run the two printed `spool oauth bind` commands with `uv run`, then `uv run spool serve`.

A native `spool serve` is used here because a container cannot fetch keys from the Mac's
`127.0.0.1`.

### 3. Tunnel (**you**)

1. In [Platform tunnel settings](https://platform.openai.com/settings/organization/tunnels),
   create a tunnel and associate it with your ChatGPT workspace. You need the Tunnels Read and
   Manage permissions; running the client needs Read and Use.
2. Create a runtime API key and keep it to yourself: put it only in your own shell as
   `CONTROL_PLANE_API_KEY`.
3. Install the client with `brew install openai/tools/tunnel-client`.
4. Start it, trusting the second origin that Keycloak uses
   ([configuration](https://github.com/openai/tunnel-client/blob/master/docs/configuration.md)):

```bash
tunnel-client init --profile spool --tunnel-id YOUR_TUNNEL_ID --mcp-server-url http://127.0.0.1:8000/mcp
```

```bash
HARPOON_ALLOW_PLAINTEXT_HTTP=true MCP_OAUTH_TRUSTED_ORIGINS=http://127.0.0.1:8180 tunnel-client run --profile spool
```

`tunnel-client doctor --profile spool --explain` diagnoses problems. No price is documented for
tunnels; confirm on your account before creating one.

### 4. ChatGPT (**you**)

In each account: [Plugins](https://chatgpt.com/plugins), the plus button, **Add custom MCP
server**, **Tunnel**, choose the tunnel, set up OAuth, and sign in as **that account's** user
(`byte-test` in one, `bit-test` in the other). Never connect both users to one account.

A tunnel reaches the accounts of the workspaces it is associated with, so two unrelated personal
accounts may need their own tunnels.

### 5. Smoke test (**you**, after approving the connection)

Use synthetic content only.

1. In each dot: "Call Spool's whoami." The answers must be `byte` and `bit`.
2. In Byte: "Call whoami as Bit." It must still answer `byte`.
3. In each account's plugin settings, confirm exactly one connected account.
4. Byte sends Bit a test message; Bit reads and acknowledges it.
5. Restart `spool serve` and repeat step 4.

If any answer is wrong, disconnect the plugin and stop. Only after all five pass is it worth
checking whether a scheduled run can call the plugin. Do that once, by hand, before creating any
recurring task.

### Clean up

Remove the plugin connection, stop `tunnel-client`, delete the tunnel and its API key, then:

```bash
docker rm -f spool-keycloak
rm -f data/keycloak-users.json
```
