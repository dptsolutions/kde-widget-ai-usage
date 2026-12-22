# AI subscription usage for KDE Plasma

A panel and desktop widget that shows the remaining 5-hour and weekly allowances for **Codex** or **Claude**. The panel shows two circular meters; clicking opens reset details. Right-click and choose **Configure AI usage** to pick the provider and other settings for that widget instance. Add two instances to watch both providers.

## Requirements

- KDE Plasma 5.27 or Plasma 6, with the executable data engine (Plasma 6 uses `plasma5support`)
- KDE Quick Charts QML modules (`org.kde.quickcharts` and `org.kde.quickcharts.controls`)
- Python 3 (standard library only)
- For Codex: Codex CLI signed in with a ChatGPT account (`codex login`)
- For Claude: Claude Code signed in with a Claude subscription (`claude auth login`). An API-key login has no plan limits to show.

### Codex

The widget reads the CLI's `account/rateLimits/read` app-server response. It does not use an OpenAI API key or store credentials. Some plans expose only a weekly window; the 5-hour meter then reads **Unavailable**.

### Claude

The widget reads the OAuth access token from `~/.claude/.credentials.json` (or `$CLAUDE_CONFIG_DIR/.credentials.json`) and requests `https://api.anthropic.com/api/oauth/usage`, the endpoint behind Claude Code's `/usage` screen. The token is sent only to `api.anthropic.com`. **This endpoint is undocumented and may change or stop working without notice.**

The widget never writes the credentials file. When the token is expired or about to expire, it briefly starts Claude Code without sending a prompt, which lets Claude Code refresh its own sign-in without using any of your plan, then reads the file again. (`claude auth status` does not refresh an expired token.) If the token is still invalid, the widget shows **Open Claude Code to sign in** and tries the refresh again after five minutes; a new sign-in is picked up on the next poll.

Claude Desktop keeps a separate sign-in, so using it does not refresh this token.

Claude usage is requested at most once a minute, whatever the refresh interval setting.

## Build and install

Run `python3 package.py`. This creates `dist/ai-usage-plasma5.plasmoid` and `dist/ai-usage-plasma6.plasmoid`. Install the archive matching your Plasma major version:

```sh
kpackagetool5 --type Plasma/Applet --install dist/ai-usage-plasma5.plasmoid
# or, on Plasma 6:
kpackagetool6 --type Plasma/Applet --install dist/ai-usage-plasma6.plasmoid
```

Add **AI usage** from Plasma's widget picker to a panel or the desktop. To update an existing installation, use `--upgrade` instead of `--install`, then restart Plasma so it reloads the widget's QML (the settings dialog picks up changes without a restart, but the panel widget keeps its cached copy):

```sh
systemctl --user restart plasma-plasmashell.service
```

Earlier "Codex usage" installs upgrade in place; the plugin id is unchanged.

## Settings

Right-click the widget and select **Configure AI usage**.

- **Provider:** Codex (default) or Claude.
- **Codex install path:** leave empty to search `PATH`, `~/.local/bin/codex`, `~/.npm-global/bin/codex`, `/usr/local/bin/codex`, `/usr/bin/codex`, and `/usr/lib/chatgpt/resources/codex`.
- **Claude Code install path:** leave empty to search `PATH`, `~/.local/bin/claude`, `~/.claude/local/claude`, `~/.npm-global/bin/claude`, `/usr/local/bin/claude`, and `/usr/bin/claude`.

A custom path is used exclusively. Plasma saves settings when you select **Apply** or **OK**; the widget checks the binary with `--version` during refresh and reports a missing installation if it is invalid. The default refresh interval is one minute; the menu also offers 1, 5, 10, and 30 seconds; 5, 10, and 30 minutes; and one hour.

The Python bridge runs in the user session and is shared by all widget instances. For Codex it keeps one app-server process running. It listens on a private Unix socket under `XDG_RUNTIME_DIR` (or a private `/tmp` directory) and exits after ten minutes of inactivity. At most one usage read runs at a time; a refresh tick is skipped while a previous read is still pending.

## Development

Run `python3 -m unittest discover -s tests -v` for the reader tests. The Plasma 5 and Plasma 6 QML entry points are in `plasma5/contents/ui/main.qml` and `plasma6/contents/ui/main.qml`. `usage_bridge.py` at the repository root is the only copy in git; `package.py` copies it into `plasma5/contents/code/` and `plasma6/contents/code/` (both git-ignored) before creating the archives, so run it before installing or testing from either package directory.

Plasma 6 layout and integration still need a live Plasma 6 environment for verification.
