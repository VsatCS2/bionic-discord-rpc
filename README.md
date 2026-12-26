# Bionic → Discord Rich Presence

Shows what you are doing in **LM Studio Bionic** on your Discord profile, e.g.:

> **Playing Bionic**
> Discord RPC for Bionic App Activity
> DeepSeek-V4.1-Flash · 163k ctx
> *elapsed timer · working/idle on hover · cloud/local badge · LM Studio button*

![Bionic Rich Presence card](assets/preview-card.png)

**No Discord app to create, no image uploads.** By default the bridge uses the
project's shared “Bionic” Discord application and its uploaded art, so setup is
just “run the script”.

The bridge reads the active session from Bionic's own local session databases
(**read-only**) — no message content, no prompts, no file contents leave your
machine. Only the session title, model name, context size, project name and
session start time are sent to Discord, and only to the local Discord desktop
client over its IPC pipe.

**Requirements:** Python 3.8+ and the Discord **desktop** app. The runtime uses
only the Python standard library; Pillow and numpy are needed only to
regenerate the art.

**Platforms:** Windows gets full chat-tab tracking (UI Automation). macOS and
Linux publish the session databases + Discord IPC the same way, falling back to
the most recently active chat.

---

## 1. Setup

**No Discord developer setup.** The bridge uses the project's shared
“Bionic” Discord application and its uploaded art, so you do **not** create an
app, copy IDs, or upload images. You only need:

1. **Python 3.8+** — <https://www.python.org/downloads/> (on Windows, tick
   “Add Python to PATH”).
2. The **Discord desktop app** running and signed in.
3. Discord → **User Settings → Activity Privacy → “Share your detected
   activities with others”** enabled (needed for any Rich Presence; wording
   varies by client version).

### Optional: use your own Discord application

Want a custom name/icon, or prefer not to use the shared app? Then:

1. Open <https://discord.com/developers/applications> → **New Application**
   (its name is what friends see in **Playing …**).
2. On **General Information**, copy the **Application ID**.
3. Set it in `config.json` (`"clientId": "…"`); the file is created on first
   run and is git-ignored.
4. In **Rich Presence → Art Assets**, upload the three PNGs from
   [`assets/`](assets) using these exact names:

   | File | Upload as | Used for |
   | --- | --- | --- |
   | `assets/bionic.png` | `bionic` | large app icon |
   | `assets/cloud.png` | `cloud` | badge for cloud models |
   | `assets/local.png` | `local` | badge for local GGUF models |

   Missing art does not break anything — Discord simply hides those images.
   Regenerate the art with `python assets/make_icons.py`.

## 2. Run it

```bat
python bionic_rpc.py --preview   :: see what would be shown, no Discord needed
python bionic_rpc.py             :: run the bridge (keep it running)
```

The first launch writes `config.json` with the shared application ID and
default settings, so there is nothing to edit.

Or double-click `start.bat` (console) / `start_hidden.vbs` (no console).
`preview.bat` shows the current status once.

### Run at login (Windows)

Press `Win+R`, type `shell:startup`, press Enter, and put a shortcut to
`start_hidden.vbs` in that folder.

**macOS/Linux:** run `python3 bionic_rpc.py` the same way, e.g. from a
systemd user unit or a login item.

## 3. Options (`config.json`)

| Key | Default | Meaning |
| --- | --- | --- |
| `clientId` | `""` | Discord Application ID (required). |
| `bionicHome` | `""` | Bionic data folder. Empty = `~/.lmstudio/apps/bionic`. |
| `pollSeconds` | `4` | How often to check for changes (minimum 2). |
| `refreshSeconds` | `300` | Re-send the same presence every N seconds (picks up newly uploaded art). |
| `followActiveProject` | `true` | Follow the Bionic window's active project (Windows; see below). |
| `trackFocusedChat` | `true` | Follow the selected chat tab via UI Automation (Windows; see below). |
| `activeWindowSeconds` | `240` | A session updated within this window counts as "working". |
| `hideAfterIdleSeconds` | `1800` | Clear when Bionic is closed and nothing changed for this long. While a chat is open the card stays. `0` = never clear. |
| `showProject` | `true` | Include the project name in the hover text. |
| `showModel` | `true` | Include the model name. |
| `showContext` | `true` | Show the estimated context usage (e.g. `163k ctx`). |
| `showElapsed` | `true` | Elapsed timer starting when the session started. |
| `modelBadge` | `true` | Show a cloud/local badge for the model (uses `cloud`/`local` art). |
| `detailsTemplate` | `"{title}"` | First line template; placeholders: `{title}`, `{model}`, `{project}`, `{status}`, `{context}`. |
| `stateTemplate` | `"{model} · {context}"` | Second line while working (empty placeholders are dropped). |
| `idleStateTemplate` | `"{model} · {status}"` | Second line while idle. |
| `activeText` / `idleText` | `"working"` / `"idle"` | Status words used by `{status}` and the hover text. |
| `largeImageKey` / `largeImageText` | `"bionic"` / `"LM Studio Bionic · {status} · {project}"` | Large icon and its hover text (templates supported). |
| `smallImageKey` / `smallImageText` | `""` | Override the automatic cloud/local badge. |
| `cloudBadgeKey` / `localBadgeKey` | `"cloud"` / `"local"` | Art asset keys used by `modelBadge`. |
| `buttons` | LM Studio link | Up to 2 `{"label": "...", "url": "https://..."}` buttons. |

Changes are picked up when the bridge restarts.

### Following the focused chat

On Windows the bridge reads the **selected chat tab** from Bionic's UI
Automation tree (the same accessibility data a screen reader uses) and shows
that chat, even if it is old and idle. Tab titles can carry status suffixes
such as “Working”, which are matched against the session titles in the
session databases. The window title (`Bionic - <project>`) is used as a
fallback and tie-breaker.

Chromium only exposes that tree when accessibility is on. If the tabs are not
visible, the bridge briefly flips the Windows screen-reader flag
(`SPI_SETSCREENREADER`), reads the tabs, and restores the setting immediately
— no install, no permanent system change. Set `"trackFocusedChat": false` to
skip UI Automation entirely, or `"followActiveProject": false` to always use
the newest chat across all projects.

While a chat is open the card stays visible; it is only cleared when the
Bionic window is gone and the chat has been idle longer than
`hideAfterIdleSeconds`.

## 4. Command line

```
python bionic_rpc.py [--preview | --list | --once | --clear]
                     [--client-id ID] [--bionic-home PATH]
                     [--poll SECONDS] [--debug] [--version]
```

* `--preview` – print the exact payload without touching Discord.
* `--list` – list the latest session in every Bionic project.
* `--once` – connect, publish one update, exit (for testing; the presence
  disappears when the process exits).
* `--clear` – remove the presence.

## 5. Troubleshooting

| Symptom | Fix |
| --- | --- |
| `Invalid Client ID` | `clientId` is empty or wrong — copy the **Application ID**, not the public key/token. |
| `Could not connect to Discord` | The Discord **desktop** app must be running (browser version has no IPC). Discord Canary/PTB also expose `discord-ipc-0…9`, which are tried automatically. |
| Presence stays empty | Enable "Share your detected activities" in Discord's Activity Privacy settings. |
| Shows the wrong chat | The focused chat tab is read via UI Automation on Windows. If accessibility is unavailable, the bridge falls back to the active project or newest chat. Check `--preview` and the log's `Following chat:` lines. |
| Custom LM Studio location | Set `bionicHome` (e.g. `D:/LMStudio/.lmstudio/apps/bionic`) or pass `--bionic-home`. |
| Background start does nothing | `pythonw.exe` must be on `PATH`; run `start.bat` once to see errors, and check `bionic-rpc.log`. |

Logs are written to `bionic-rpc.log` next to the script (rotated, 512 KB).
Only one copy of the bridge can run at a time (a lock file prevents duplicates);
if you see "already running", that is expected — close the extra window.

A healthy run logs these lines:

```
INFO  Following chat: Discord RPC for Bionic App Activity
INFO  Connected to Discord via \\.\pipe\discord-ipc-0
INFO  Presence -> 'Discord RPC for Bionic App Activity' | 'DeepSeek-V4.1-Flash · 163k ctx'
```

### It publishes, but my profile still shows nothing

* Discord status **Invisible** hides all activity — switch to Online/Idle/DND.
* Enable **User Settings → Activity Privacy → Share your detected activities
  with others** (older clients: Game Activity → “Display current activity as a
  status message”).
* You must be looking at the same account in the **desktop** app (not the
  browser version), and give it a few seconds.
* Check `bionic-rpc.log` for `Presence ->` lines; if Discord rejects the data
  it is logged as a warning there.
* If the icon or cloud/local badge is missing, upload the PNGs from
  [`assets/`](assets) to the app's **Rich Presence → Art Assets** (names must
  be `bionic`, `cloud`, `local`).
* Transient `Timed out waiting for Discord to complete the handshake` warnings
  during a Discord restart are normal; the bridge reconnects automatically.

## How it works

1. Every `pollSeconds` (default 4 s), the bridge reads the selected chat tab
   (UI Automation) and the window title, then opens the session databases
   read-only to find that chat (falling back to the active project's or the
   newest root session). Sub-sessions such as the shell-approval reviewer and
   compaction workers are skipped; temporary “Unnamed Session” tabs are
   supported.
2. It reads the session title, `modelSpecifier` and `project.json` name.
3. It also reads the session's first message time (elapsed timer), the estimated
   context size and whether the model is cloud or local (badge), then renders
   the two Discord lines and sends `SET_ACTIVITY` over the Discord IPC pipe
   (`\\.\pipe\discord-ipc-N` on Windows, `discord-ipc-N` in
   `$XDG_RUNTIME_DIR`/`$TMPDIR` elsewhere), rate-limited and only on change.
   On Windows the pipe uses overlapped I/O, because a pending synchronous read
   would otherwise block the next write (a real bug that made presence silent).
4. On exit (Ctrl+C) the presence is cleared.

## Privacy

The bridge reads only session metadata (title, model, context estimate, project
and first-message time) from Bionic's SQLite files, opened read-only. Nothing is
sent anywhere except your local Discord client over its IPC pipe; there is no
network server or telemetry. The default application ID is a public identifier
(the project's shared Discord app); no data is sent to its owner. On Windows, when Chromium's accessibility tree is
not already on, the bridge briefly flips the system screen-reader flag so the
chat tab titles become readable, then restores it immediately. You can disable
that path with `"trackFocusedChat": false`.

## License

MIT — see [LICENSE](LICENSE).
