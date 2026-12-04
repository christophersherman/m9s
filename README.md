# m9s

**A `k9s`-inspired terminal email client built on [`himalaya v3`](https://github.com/pimalaya/himalaya) and [Textual](https://textual.textualize.io/).**

`m9s` reuses your existing `himalaya` accounts and authentication without touching credentials. It starts **read-only by default** — opening a message never marks it seen, and nothing is flagged, moved, or deleted unless you explicitly unlock write triage with `:rw` or `--rw`.

![m9s demo — k9s inbox HUD, split Rich HTML preview, OTP code panel, Describe SPF/DKIM/DMARC inspector, threading, live filter, Vim Visual Line triage, Pulse telemetry dashboard, and skins](docs/demo.gif)

*Recorded with synthetic demo data: inbox HUD → right-split Rich HTML preview (tables, CTA buttons, OTP code box) → full Reader & `d` Describe → `t` threading & `/` live filter → `V` Vim Visual Line triage with `:rw` → `:pulse` telemetry → `:skin dracula` & `tokyo-night`.*

## Features

- **k9s Chrome & Navigation** — 3-column top HUD with aligned shortcut columns, framed resource tables with centered titles, bottom chevron breadcrumbs, top-docked `:` command bar with Tab autocomplete & persisted history, and `-` last-view toggle.
- **Persistent IMAP Speed + Local SQLite Cache** — Pools persistent `himalaya repl` sessions per account, streams accounts into the table as each finishes, paints instantly from `~/.cache/m9s/cache.sqlite3` (`0600`) on startup, and prefetches bodies for unread & top messages in the background.
- **Rich HTML & Clean-Text Rendering** — BeautifulSoup DOM renderer turns link-heavy HTML/MJML/marketing emails into clean terminal documents: headings, clickable OSC 8 CTA pill buttons, rounded data tables, OTP code boxes, quote collapsing (`Q`), link-spoof warnings (`⚠ actual-host`), and collapsed tracking URLs (`T` cycles `rich` ↔ `clean-text` ↔ `raw-text`, `W` toggles 96-col reading measure).
- **Vim Visual Line Mode & Fast Triage** — Press `V` to select contiguous ranges with vim motions (`j`/`k`, `4j`, `g`/`G`, `Ctrl-d`/`Ctrl-u`, `o` to flip ends, `Space` to pin ranges, `Ctrl-a` mark all). Chain `M` (mark read) → `X` (delete) without losing your selection, or triage directly inside the Reader with `M`, `*`, `e` (archive), `v` (move), `X` (delete), and 10-step `U` undo.
- **Rich Filtering, Cursor Pivots & Server Search** — `/` live local filter supports `from:`, `to:`, `acct:`, `subj:`, `is:unread`, `is:star`, `has:att`, `size:>50k`, `age:<24h`, `-negation`, `"phrases"`, and `~regex`. Press `=f`, `=d`, `=s`, or `=t` to pivot immediately from the row under the cursor. Press `S` (or `:search`) for full server-side IMAP `pimdir` search.
- **k9s Inspectors & Telemetry** — `d` (**Describe**: envelope, SPF/DKIM/DMARC with `authserv-id` verification, Reply-To mismatch check, MIME tree, delivery hops), `y` (**Raw RFC 5322**: base64 collapsed, `/` search, `e` export `.eml`), `~` / `:pulse` (account health bars, 14-day sparkline, clickable top senders), `a` attachments download, `o`/`f` links picker & copy, `c` OSC 52 yank menu.
- **6 Built-In Skins & Saved Views** — Switch live with `:skin` (`k9s`, `dracula`, `catppuccin`, `nord`, `tokyo-night`, `gruvbox`) and define custom `:commands` in `~/.config/m9s/views.toml`.
- **Terminal Security** — Sanitizes raw ANSI/OSC/CSI escape sequences, C0/C1 controls, and Unicode bidi overrides from untrusted mail payloads before rendering.

## Prerequisites

- Python `>= 3.11`
- [`himalaya` v3.x](https://github.com/pimalaya/himalaya) configured with one or more accounts (`himalaya account list --json` should work)

## Installation

Install with [`uv`](https://docs.astral.sh/uv/):

```bash
uv tool install git+https://github.com/christophersherman/m9s
```

Or from a local clone:

```bash
git clone https://github.com/christophersherman/m9s.git
cd m9s
uv tool install .
```

## Quick Start

```bash
m9s                          # Start read-only across all configured himalaya accounts
m9s -p right -t              # Start with right-hand split preview and conversation threading
m9s -a work -m Sent          # Start on a specific account and mailbox
m9s --skin dracula           # Choose a skin
m9s --rw                     # Start with write triage unlocked
```

## Keybindings

| Area | Keys | Action |
|---|---|---|
| **Move** | `j`/`k`, `g`/`G`, `Ctrl-d`/`Ctrl-u`, `Ctrl-f`/`Ctrl-b` | Vim / k9s table & reader scrolling |
| **Select** | `V`, `4j`, `o`, `Space`, `Ctrl-a`, `Ctrl-\` | Visual Line mode, count motions, flip ends, pin/mark, mark all, clear marks |
| **Contexts** | `0`, `1`–`9`, `-`, `m`, `:ac` | All accounts, account slot, last view, mailboxes, accounts view |
| **Filter / Search** | `/`, `S`, `=f`/`=d`/`=s`/`=t`, `u`, `:` | Local filter, IMAP search, cursor pivots, unread only, command bar |
| **Layout** | `p`/`P`, `Ctrl-j`/`Ctrl-k`, `Tab`, `t`, `s`/`D`/`F`/`Z`/`A` | Split preview, scroll preview, swap focus, threads, column sort |
| **Inspect** | `Enter`/`l`, `d`, `y`, `a`, `o`, `c`, `~`, `?` | Read, Describe, Raw RFC 5322, Attachments, Links, Copy, Pulse, Help |
| **Reader** | `[`/`]` (`J`/`K`), `T`, `W`, `Q`, `H`, `f`, `/`, `n`/`N` | Prev/next msg, cycle rich/clean/raw, width, collapse quotes, headers, copy link `#`, find |
| **Triage (`:rw`)** | `:rw` / `:ro`, `M`, `*`, `e`, `v`, `X`/`Del`, `U` | Unlock/lock RW, toggle read, star, archive, move, delete (`y` confirm), undo |
| **Quit** | `:q`, `Ctrl-c` | Quit `m9s` (`q` exits sub-screens without exiting the app) |

## Configuration

### `~/.config/m9s/config.json`

Created automatically when you change skins or layout preferences. Optional fields:

```json
{
  "skin": "k9s",
  "threaded": false,
  "preview_mode": "off",
  "page_size": 60,
  "refresh_seconds": 90,
  "rw_idle_relock_minutes": 15,
  "account_order": ["personal", "work"],
  "account_colors": {
    "personal": "#5fafff",
    "work": "#87d787"
  },
  "trusted_authserv_ids": ["mx.example.com"]
}
```

### Saved Views (`~/.config/m9s/views.toml`)

Create custom k9s-style `:commands` that autocomplete on `Tab`:

```toml
[invoices]
context = "all"
mailbox = "Inbox"
filter = "subj:invoice or from:billing"
sort = "date"
description = "Billing and invoices"

[unread_work]
context = "work"
mailbox = "Inbox"
unread_only = true
threaded = true
description = "Unread work threads"
```

## Development

```bash
uv run --with pytest --with textual --with beautifulsoup4 pytest
```

## License

MIT — see [LICENSE](LICENSE).
