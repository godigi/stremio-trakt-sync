# stremio-trakt-sync

Zero-dependency Python CLI that fills the gaps in Stremio's built-in Trakt integration:

- **2-way additive watch history sync (`Stremio <-> Trakt`)** — manually marking movies or TV episodes as watched in Stremio syncs to Trakt, and items marked watched on Trakt sync back to Stremio automatically.
- **Stremio `Liked` & `Loved` → Trakt ratings** — maps your built-in Stremio 👍 **Liked** (`8/10`) and ❤️ **Loved** (`10/10`) reactions to Trakt ratings (configurable).
- **Safe & non-destructive** — additive-only (never deletes or unwatches items on either side), preserves existing manual Trakt ratings (unless `--force-ratings` is passed), and writes new Trakt-only watch history into Stremio with `removed: true, temp: true` so it shows **Watched** checkmarks without cluttering your Library tab or Continue Watching row.
- **Up-to-date APIs** — supports Trakt's secretless PKCE / Device OAuth on `auth.trakt.tv` with automatic token rotation, paginated Trakt sync endpoints with `last_updated_at` caching, Stremio's `likes.stremio.com` catalogs, and a faithful Python port of `stremio-watched-bitfield`.

> **Note:** This is a personal utility shared in case it helps others—issues and PRs are welcome!

## Requirements

- Python 3.10+ (standard library only — no third-party packages required)

## Installation

### Option 1: Install globally with `pipx` or `uv`

```bash
pipx install git+https://github.com/godigi/stremio-trakt-sync.git
# or:
uv tool install git+https://github.com/godigi/stremio-trakt-sync.git
```

### Option 2: Run directly from a git clone

```bash
git clone https://github.com/godigi/stremio-trakt-sync.git
cd stremio-trakt-sync
./stremio-trakt-sync --help
```

Optionally symlink it onto your `PATH`:

```bash
ln -sf "$(pwd)/stremio-trakt-sync" ~/.local/bin/stremio-trakt-sync
```

## Setup

1. Create a free Trakt app at https://developer.trakt.tv/apps:
   - **Name:** `Stremio Sync` (or anything you like)
   - **Redirect URI:** `urn:ietf:wg:oauth:2.0:oob`
   - Copy the **Client ID** (newer Trakt PKCE apps do not issue a Client Secret—just leave it blank when prompted).

2. Run interactive setup:

```bash
stremio-trakt-sync setup
```

- **Stremio:** Sign in with email & password (only the returned `authKey` is saved, never your password), or paste an existing `authKey` if you use social login.
- **Trakt:** Paste your Client ID and approve the short device code at `https://auth.trakt.tv/activate`.

Credentials and sync caches are stored locally under `~/.config/stremio-trakt-sync/` with mode `0600`.

## Usage

```bash
# Preview changes without modifying Trakt or Stremio
stremio-trakt-sync sync --dry-run

# Run 2-way watched history sync + Stremio Liked/Loved -> Trakt ratings
stremio-trakt-sync sync

# Run Stremio -> Trakt only (skip Trakt -> Stremio)
stremio-trakt-sync sync --one-way

# Overwrite existing manual Trakt ratings with Stremio Liked/Loved ratings
stremio-trakt-sync sync --force-ratings

# Bypass the local Trakt show-progress cache or retry previously not-found items
stremio-trakt-sync sync --no-cache --retry-not-found

# Show connected accounts, token expiry, last sync, errors, and schedule status
stremio-trakt-sync status

# Run live health checks against Stremio, Likes, Cinemeta, Trakt, and schedule
stremio-trakt-sync doctor
```

## Automatic Daily Sync

### macOS (`launchd`)

Built-in support for a daily macOS LaunchAgent (runs missed jobs automatically when your Mac wakes from sleep):

```bash
# Install daily sync at 04:00 local time (default)
stremio-trakt-sync schedule install

# Or pick a custom time (e.g. 22:30)
stremio-trakt-sync schedule install --hour 22 --minute 30

# Check status or uninstall
stremio-trakt-sync schedule status
stremio-trakt-sync schedule uninstall
```

Logs are written to `~/Library/Logs/stremio-trakt-sync.log`.

### Linux (`cron`)

Add an entry via `crontab -e`:

```cron
0 4 * * * /path/to/stremio-trakt-sync sync >> ~/.local/state/stremio-trakt-sync.log 2>&1
```

## Customizing Liked / Loved Ratings

Edit `~/.config/stremio-trakt-sync/config.json` to change the default `8` / `10` mapping:

```json
{
  "preferences": {
    "liked_rating": 7,
    "loved_rating": 10
  }
}
```

## Development & Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
