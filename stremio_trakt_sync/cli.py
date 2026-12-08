"""Command-line interface for stremio-trakt-sync."""

from __future__ import annotations

import argparse
import getpass
import os
import stat
import sys
import time
from datetime import datetime

from . import __version__
from .config import (
    CONFIG_PATH,
    DEFAULT_LIKED_RATING,
    DEFAULT_LOVED_RATING,
    load_config,
    load_state,
    save_config,
)
from .launchd import LOG_PATH, install_schedule, schedule_status, uninstall_schedule
from .stremio import (
    StremioError,
    fetch_liked_and_loved,
    fetch_series_meta,
    login as stremio_login,
    verify_auth_key,
)
from .sync import build_trakt_client, run_sync
from .trakt import TraktClient, TraktError


def _prompt_rating(label: str, default: int) -> int:
    while True:
        raw = input(f"  {label} [1-10] (default {default}): ").strip()
        if not raw:
            return default
        if raw.isdigit() and 1 <= int(raw) <= 10:
            return int(raw)
        print("    Please enter a whole number from 1 to 10.")


def _validate_rating(val: int, name: str) -> int:
    if not (1 <= val <= 10):
        raise RuntimeError(f"{name} must be between 1 and 10 (got {val}).")
    return val


def cmd_setup(args: argparse.Namespace) -> int:
    config = load_config()
    prefs = config.setdefault("preferences", {})
    prefs.setdefault("liked_rating", DEFAULT_LIKED_RATING)
    prefs.setdefault("loved_rating", DEFAULT_LOVED_RATING)
    prefs.setdefault("sync_watchlist", False)

    print("=== Stremio -> Trakt Sync Setup ===\n")

    run_stremio = not args.trakt_only and not args.preferences_only
    run_trakt = not args.stremio_only and not args.preferences_only
    run_prefs = (
        args.preferences_only
        or (not args.stremio_only and not args.trakt_only)
        or args.liked_rating is not None
        or args.loved_rating is not None
        or args.sync_watchlist is not None
    )

    # --- Step 1: Stremio ---
    if run_stremio:
        print("Step 1/3: Stremio Authentication")
        stremio_auth_key = args.stremio_auth_key
        stremio_email = None

        if not stremio_auth_key:
            print("  Choose how to authenticate with Stremio:")
            print("    1) Email & password (fetches authKey directly; password is NOT saved)")
            print("    2) Paste existing Stremio authKey (useful for Facebook/Apple login)")
            choice = input("  Choice [1/2] (default 1): ").strip() or "1"

            if choice == "2":
                stremio_auth_key = getpass.getpass("  Paste Stremio authKey: ").strip()
            else:
                email = input("  Stremio email: ").strip()
                password = getpass.getpass("  Stremio password: ")
                stremio_auth_key, user = stremio_login(email, password)
                stremio_email = user.get("email") or email

        if not stremio_email:
            user = verify_auth_key(stremio_auth_key)
            stremio_email = user.get("email") or user.get("fullname") or user.get("_id")

        config["stremio"] = {
            "auth_key": stremio_auth_key,
            "account": stremio_email,
        }
        save_config(config)
        print(f"  Connected to Stremio account: {stremio_email}\n")

    # --- Step 2: Trakt ---
    if run_trakt:
        print("Step 2/3: Trakt Authentication")
        existing_trakt = config.get("trakt") or {}
        client_id = args.trakt_client_id or existing_trakt.get("client_id")
        client_secret = args.trakt_client_secret or existing_trakt.get("client_secret")

        if not client_id or args.reconfigure_trakt_app:
            print("  Create a free Trakt app (takes ~1 min):")
            print("    1. Visit https://developer.trakt.tv/apps")
            print("    2. Create a new app (Redirect URI: urn:ietf:wg:oauth:2.0:oob)")
            print("    3. Paste the Client ID below (no Client Secret needed for PKCE apps).\n")
            client_id = input("  Trakt Client ID: ").strip()
            secret_input = getpass.getpass("  Trakt Client Secret (leave blank for PKCE apps): ").strip()
            client_secret = secret_input or None

        trakt = TraktClient(client_id=client_id, client_secret=client_secret)
        device = trakt.request_device_code()
        print("\n  Authorize this app on Trakt:")
        print(f"    1. Open:  {device['verification_url']}")
        print(f"    2. Enter: {device['user_code']}")
        print("  Waiting for you to approve on Trakt...")

        tokens = trakt.poll_device_token(
            device_code=device["device_code"],
            interval=int(device.get("interval", 5)),
            expires_in=int(device.get("expires_in", 600)),
        )
        settings = trakt.get_user_settings()
        username = (settings.get("user") or {}).get("username") or "unknown"

        trakt_data = {
            "client_id": client_id,
            "access_token": tokens["access_token"],
            "refresh_token": tokens.get("refresh_token"),
            "created_at": int(tokens.get("created_at") or time.time()),
            "expires_in": int(tokens.get("expires_in") or 86400),
            "username": username,
        }
        if client_secret:
            trakt_data["client_secret"] = client_secret
        config["trakt"] = trakt_data
        save_config(config)
        print(f"  Connected to Trakt account: @{username}\n")

    # --- Step 3: Preferences ---
    if run_prefs:
        print("Step 3/3: Sync Preferences")
        has_cli_prefs = (
            args.liked_rating is not None
            or args.loved_rating is not None
            or args.sync_watchlist is not None
        )
        if args.liked_rating is not None:
            prefs["liked_rating"] = _validate_rating(args.liked_rating, "--liked-rating")
        elif not has_cli_prefs:
            prefs["liked_rating"] = _prompt_rating(
                "Trakt rating for Stremio Liked (thumbs up)",
                int(prefs.get("liked_rating", DEFAULT_LIKED_RATING)),
            )

        if args.loved_rating is not None:
            prefs["loved_rating"] = _validate_rating(args.loved_rating, "--loved-rating")
        elif not has_cli_prefs:
            prefs["loved_rating"] = _prompt_rating(
                "Trakt rating for Stremio Loved (heart)",
                int(prefs.get("loved_rating", DEFAULT_LOVED_RATING)),
            )

        if args.sync_watchlist is not None:
            prefs["sync_watchlist"] = bool(args.sync_watchlist)
        elif not has_cli_prefs:
            cur_wl = bool(prefs.get("sync_watchlist", False))
            prompt_hint = "Y/n" if cur_wl else "y/N"
            ans = input(
                f"  Sync Trakt Watchlist <-> Stremio Library tab? [{prompt_hint}]: "
            ).strip().lower()
            if ans in ("y", "yes"):
                prefs["sync_watchlist"] = True
            elif ans in ("n", "no"):
                prefs["sync_watchlist"] = False

        config["preferences"] = prefs
        save_config(config)
        wl_str = "enabled" if prefs.get("sync_watchlist") else "disabled"
        print(
            f"  Preferences saved: Liked={prefs['liked_rating']}/10, "
            f"Loved={prefs['loved_rating']}/10, Watchlist sync={wl_str}\n"
        )

    print(f"Credentials saved securely (mode 0600) to: {CONFIG_PATH}")
    print("Next step: run `stremio-trakt-sync sync --dry-run` to preview what will sync.")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    run_sync(
        dry_run=args.dry_run,
        force_ratings=args.force_ratings,
        two_way=not args.one_way,
        use_cache=not args.no_cache,
        retry_not_found=args.retry_not_found,
        allow_empty=args.allow_empty,
        sync_watchlist=args.sync_watchlist,
        wait_network=args.wait_for_network,
        verbose=args.verbose,
    )
    return 0


def cmd_doctor(_args: argparse.Namespace) -> int:
    """Run live end-to-end health checks against Stremio, Cinemeta, Trakt, and local config."""
    print(f"stremio-trakt-sync v{__version__} doctor\n")
    all_ok = True

    def _ok(label: str, detail: str) -> None:
        print(f"  [OK]   {label}: {detail}")

    def _warn(label: str, detail: str) -> None:
        print(f"  [WARN] {label}: {detail}")

    def _fail(label: str, detail: str) -> None:
        nonlocal all_ok
        all_ok = False
        print(f"  [FAIL] {label}: {detail}")

    # 1. Config & permissions
    if not CONFIG_PATH.exists():
        _fail("Config", f"Not found at {CONFIG_PATH}. Run `stremio-trakt-sync setup`.")
        return 1
    try:
        config = load_config()
        mode = stat.S_IMODE(os.stat(CONFIG_PATH).st_mode)
        if mode & 0o077:
            _warn("Config", f"Loaded {CONFIG_PATH}, but permissions are {oct(mode)} (recommend chmod 600)")
        else:
            _ok("Config", f"Loaded {CONFIG_PATH} (mode {oct(mode)})")
    except Exception as exc:
        _fail("Config", str(exc))
        return 1

    # 2. Stremio authKey
    auth_key = (config.get("stremio") or {}).get("auth_key")
    if not auth_key:
        _fail("Stremio API", "No auth_key configured. Run `stremio-trakt-sync setup --stremio-only`.")
    else:
        try:
            user = verify_auth_key(auth_key)
            acct = user.get("email") or user.get("_id")
            _ok("Stremio API", f"Authenticated as {acct}")
        except Exception as exc:
            _fail("Stremio API", str(exc))

        # 3. Stremio Likes/Loves service
        try:
            liked, loved = fetch_liked_and_loved(auth_key)
            _ok("Stremio Likes", f"Reachable ({len(liked)} liked, {len(loved)} loved)")
        except Exception as exc:
            _warn("Stremio Likes", f"Unavailable ({exc}) — watch history sync will still work")

    # 4. Cinemeta metadata service
    meta = fetch_series_meta("tt0903747")
    if isinstance(meta, dict) and isinstance(meta.get("videos"), list) and meta["videos"]:
        _ok("Cinemeta", f"Reachable ({len(meta['videos'])} videos returned for test series)")
    else:
        _fail("Cinemeta", "Could not fetch test series metadata from v3-cinemeta.strem.io")

    # 5. Trakt API & token refresh
    trakt_cfg = config.get("trakt") or {}
    if not trakt_cfg.get("client_id") or not trakt_cfg.get("access_token"):
        _fail("Trakt API", "Not configured. Run `stremio-trakt-sync setup --trakt-only`.")
    else:
        try:
            trakt = build_trakt_client(config)
            settings = trakt.get_user_settings()
            username = (settings.get("user") or {}).get("username") or "unknown"
            _ok("Trakt API", f"Authenticated as @{username}")
        except Exception as exc:
            _fail("Trakt API", str(exc))

    # 6. Schedule (macOS)
    if sys.platform == "darwin":
        sched = schedule_status()
        if sched["installed"] and sched["loaded"]:
            _ok("Daily job", f"Loaded via launchd at {sched['schedule_time']} local time")
        elif sched["installed"]:
            _warn("Daily job", "Plist exists but is not loaded; run `stremio-trakt-sync schedule install`")
        else:
            _warn("Daily job", "Not installed (optional: `stremio-trakt-sync schedule install`)")

    print("\nAll checks passed." if all_ok else "\nOne or more checks failed.")
    return 0 if all_ok else 1


def cmd_status(_args: argparse.Namespace) -> int:
    config = load_config()
    state = load_state()
    sched = schedule_status()

    stremio_cfg = config.get("stremio") or {}
    trakt_cfg = config.get("trakt") or {}
    prefs = config.get("preferences") or {}

    print(f"stremio-trakt-sync v{__version__}")
    print(f"Config path: {CONFIG_PATH}")
    print(f"Stremio:     {stremio_cfg.get('account') or 'not configured'}")

    if trakt_cfg.get("access_token"):
        exp_ts = int(trakt_cfg.get("created_at") or 0) + int(trakt_cfg.get("expires_in") or 0)
        exp_str = datetime.fromtimestamp(exp_ts).strftime("%Y-%m-%d %H:%M") if exp_ts else "unknown"
        print(f"Trakt:       @{trakt_cfg.get('username') or 'configured'} (token auto-refreshes; current expires {exp_str})")
    else:
        print("Trakt:       not configured")

    print(
        f"Ratings map: Liked = {prefs.get('liked_rating', DEFAULT_LIKED_RATING)}/10, "
        f"Loved = {prefs.get('loved_rating', DEFAULT_LOVED_RATING)}/10"
    )
    wl_status = "enabled" if prefs.get("sync_watchlist") else "disabled (opt-in)"
    print(f"Watchlist:   {wl_status}")
    print(f"Last sync:   {state.get('last_sync_utc') or 'never'}")
    failures = int(state.get("consecutive_failures") or 0)
    if failures > 0:
        print(f"Last error:  {state.get('last_error')} ({state.get('last_error_utc')}, {failures} consecutive failure(s))")
    active_nf = sum(
        1 for exp in (state.get("not_found") or {}).values()
        if isinstance(exp, (int, float)) and exp > time.time()
    )
    if active_nf:
        print(f"Not-found:   {active_nf} item(s) paused for 30d (use `sync --retry-not-found` to retry)")
    if sched["installed"]:
        state_str = "loaded" if sched["loaded"] else "installed (not loaded)"
        print(f"Daily job:   {state_str} at {sched['schedule_time']} local time")
        print(f"Log file:    {sched['log_path']}")
    else:
        print("Daily job:   not installed (run `stremio-trakt-sync schedule install`)")
    return 0


def cmd_schedule(args: argparse.Namespace) -> int:
    if args.action == "install":
        plist = install_schedule(hour=args.hour, minute=args.minute)
        print(f"Installed daily launchd job at {args.hour:02d}:{args.minute:02d} local time.")
        print(f"  Plist: {plist}")
        print(f"  Logs:  {LOG_PATH}")
        return 0
    if args.action == "uninstall":
        removed = uninstall_schedule()
        print("Uninstalled daily launchd job." if removed else "No launchd job was installed.")
        return 0
    sched = schedule_status()
    for k, v in sched.items():
        print(f"{k}: {v}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stremio-trakt-sync",
        description="Sync Stremio watched history and Liked/Loved items to Trakt (additive).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_setup = sub.add_parser("setup", help="Authenticate Stremio/Trakt and configure sync preferences")
    p_setup.add_argument("--stremio-only", action="store_true", help="Only configure Stremio")
    p_setup.add_argument("--trakt-only", action="store_true", help="Only configure Trakt")
    p_setup.add_argument(
        "--preferences-only",
        action="store_true",
        help="Only configure ratings and watchlist preferences without re-authenticating",
    )
    p_setup.add_argument("--stremio-auth-key", help="Provide Stremio authKey non-interactively")
    p_setup.add_argument("--trakt-client-id", help="Provide Trakt Client ID")
    p_setup.add_argument("--trakt-client-secret", help="Provide Trakt Client Secret")
    p_setup.add_argument("--reconfigure-trakt-app", action="store_true", help="Re-enter Trakt Client ID/Secret")
    p_setup.add_argument("--liked-rating", type=int, help="Trakt rating (1-10) for Stremio Liked items")
    p_setup.add_argument("--loved-rating", type=int, help="Trakt rating (1-10) for Stremio Loved items")
    p_setup.add_argument(
        "--sync-watchlist",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable 2-way Trakt Watchlist <-> Stremio Library sync",
    )
    p_setup.set_defaults(func=cmd_setup)

    p_sync = sub.add_parser("sync", help="Sync watched history (2-way), Liked/Loved ratings, and optional watchlist")
    p_sync.add_argument("--dry-run", action="store_true", help="Preview changes without modifying Trakt or Stremio")
    p_sync.add_argument(
        "--one-way",
        action="store_true",
        help="Only sync Stremio -> Trakt (skip Trakt -> Stremio watched/watchlist sync)",
    )
    p_sync.add_argument(
        "--force-ratings",
        action="store_true",
        help="Overwrite existing manual Trakt ratings with Stremio Liked/Loved ratings",
    )
    p_sync.add_argument(
        "--sync-watchlist",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Override config to enable/disable Trakt Watchlist <-> Stremio Library sync for this run",
    )
    p_sync.add_argument(
        "--wait-for-network",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Wait up to 30s for network readiness before syncing (auto-enabled for background/launchd runs)",
    )
    p_sync.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass the local Trakt show-progress cache and re-fetch all shows",
    )
    p_sync.add_argument(
        "--retry-not-found",
        action="store_true",
        help="Retry items that Trakt previously reported as not found",
    )
    p_sync.add_argument(
        "--allow-empty",
        action="store_true",
        help="Allow syncing even if Stremio or Trakt suddenly returns 0 watched items",
    )
    p_sync.add_argument("-v", "--verbose", action="store_true", help="Print detailed item list")
    p_sync.set_defaults(func=cmd_sync)

    p_status = sub.add_parser("status", help="Show connection and schedule status")
    p_status.set_defaults(func=cmd_status)

    p_doctor = sub.add_parser("doctor", help="Run live health checks on Stremio, Cinemeta, Trakt, and schedule")
    p_doctor.set_defaults(func=cmd_doctor)

    p_sched = sub.add_parser("schedule", help="Manage the daily macOS launchd background job")
    p_sched.add_argument("action", choices=["install", "uninstall", "status"])
    p_sched.add_argument("--hour", type=int, default=4, help="Hour of day (0-23, default 4)")
    p_sched.add_argument("--minute", type=int, default=0, help="Minute of hour (0-59, default 0)")
    p_sched.set_defaults(func=cmd_schedule)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (StremioError, TraktError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130
