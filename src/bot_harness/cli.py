"""CLI entry point: run | dry-run | status | kill | dashboard | daemon |
behavior | queue | secrets | account."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from pathlib import Path

from bot_harness.ai.client import AIClient
from bot_harness.browser.driver import BrowserDriver
from bot_harness.config import Settings, load_platform_policy
from bot_harness.core.agent_loop import run_agent_loop
from bot_harness.guardrails.policy import Guardrails, load_audit_log
from bot_harness.logging_config import setup_logging
from bot_harness.storage.db import Store

log = logging.getLogger(__name__)
CONFIG_DIR = Path("config")


def _settings() -> Settings:
    return Settings()


async def cmd_run(args: argparse.Namespace) -> int:
    settings = _settings()
    # `dry-run` is plan-only by definition, regardless of --live.
    if args.command == "run" and args.live:
        settings.dry_run_default = False
    policy = load_platform_policy(CONFIG_DIR, args.platform)
    store = Store(settings.db_path)
    await store.init()
    guardrails = Guardrails(
        settings=settings, policy=policy, platform=args.platform,
        account=args.account, store=store,
    )

    driver = BrowserDriver(settings)
    ai = AIClient(settings)
    try:
        page = await driver.launch(args.platform, args.account)
        if args.url and page.url == "about:blank":
            from bot_harness.actions import human

            await human.human_navigate(page, args.url)
        result = await run_agent_loop(
            page=page, ai=ai, guardrails=guardrails, goal=args.goal, max_steps=args.max_steps
        )
        from bot_harness.core.agent_loop import describe_step

        print(json.dumps({
            "steps": result.steps, "completed": result.completed, "reason": result.reason,
            "history": [describe_step(step) for step in result.history],
        }, indent=2))
        return 0 if result.completed else 1
    finally:
        await ai.close()
        await driver.close()


async def _wait_for_login_close() -> None:
    if not sys.stdin.isatty():
        raise RuntimeError("Manual login requires an interactive terminal; do not use Compose -T")
    print("Press Enter here when finished to save and close: ", end="", flush=True)
    loop = asyncio.get_running_loop()
    ready = loop.create_future()
    fd = sys.stdin.fileno()

    def entered() -> None:
        loop.remove_reader(fd)
        if ready.done():
            return
        if sys.stdin.readline():
            ready.set_result(None)
        else:
            ready.set_exception(EOFError("Manual login terminal disconnected"))

    loop.add_reader(fd, entered)
    try:
        await ready
    finally:
        loop.remove_reader(fd)


async def cmd_login(args: argparse.Namespace) -> int:
    settings = _settings()
    driver = BrowserDriver(settings)
    try:
        page = await driver.launch(args.platform, args.account)
        from bot_harness.actions import human

        await human.human_navigate(page, {
            "reddit": "https://www.reddit.com/login/",
            "instagram": "https://www.instagram.com/accounts/login/",
            "tiktok": "https://www.tiktok.com/login",
        }[args.platform])
        print(f"Manual browser session for {args.platform}/{args.account}.")
        print("Sign in yourself, complete any verification, and check the signed-in username.")
        print("No AI actions or posts will run. This command does not certify login success.")
        await _wait_for_login_close()
        return 0
    finally:
        await driver.close()


def cmd_status(_args: argparse.Namespace) -> int:
    settings = _settings()
    entries = load_audit_log(settings.audit_log_path, limit=20)

    async def _counts() -> dict:
        store = Store(settings.db_path)
        await store.init()
        return {
            "behaviors": len(await store.list_behaviors()),
            "queue_pending": len(await store.list_queue(status="pending")),
            "queue_done": len(await store.list_queue(status="done")),
            "queue_failed": len(await store.list_queue(status="failed")),
        }

    counts = asyncio.run(_counts())
    print(json.dumps(
        {
            "kill_switch": settings.kill_switch_file.exists(),
            "paused": settings.paused_file.exists(),
            "recent_audit": entries,
            **counts,
        },
        indent=2,
    ))
    return 0


def cmd_kill(_args: argparse.Namespace) -> int:
    settings = _settings()
    settings.kill_switch_file.parent.mkdir(parents=True, exist_ok=True)
    settings.kill_switch_file.touch()
    print(f"kill switch engaged: {settings.kill_switch_file}")
    return 0


# ---- behaviors ----

def cmd_behavior(args: argparse.Namespace) -> int:
    settings = _settings()
    target = None
    if args.behavior_cmd == "add":
        try:
            target = Store.normalize_behavior_target(args.platform, args.target)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if args.platform == "reddit" and args.start_urls:
            print("error: Reddit behavior uses --target; do not set --start-urls",
                  file=sys.stderr)
            return 2

    async def _run() -> int:
        store = Store(settings.db_path)
        await store.init()
        if args.behavior_cmd == "add":
            await store.upsert_behavior(
                name=args.name, platform=args.platform, account=args.account,
                prompt=args.prompt, start_urls=",".join(args.start_urls or []),
                interval_minutes=args.interval, enabled=args.enabled,
                dry_run=not args.live, target=target,
            )
            print(json.dumps({
                "added": args.name, "enabled": args.enabled,
                "dry_run": not args.live, "target": target,
            }))
        elif args.behavior_cmd == "list":
            print(json.dumps(await store.list_behaviors(), indent=2))
        elif args.behavior_cmd in ("enable", "disable"):
            ok = await store.set_behavior_enabled(
                args.name, args.behavior_cmd == "enable"
            )
            print(json.dumps({
                "name": args.name,
                "enabled": args.behavior_cmd == "enable",
                "found": ok,
            }))
            return 0 if ok else 1
        return 0

    return asyncio.run(_run())


# ---- secrets / accounts ----

def cmd_secrets(args: argparse.Namespace) -> int:
    if args.secrets_cmd == "init":
        from bot_harness.secrets import generate_master_key, is_valid_key

        settings = _settings()
        if settings.harness_master_key and is_valid_key(settings.harness_master_key):
            print("HARNESS_MASTER_KEY already set in .env")
            return 0
        key = generate_master_key()
        env_path = Path(".env")
        text = env_path.read_text() if env_path.exists() else ""
        if "HARNESS_MASTER_KEY=" in text:
            import re

            text = re.sub(r"^HARNESS_MASTER_KEY=.*$", f"HARNESS_MASTER_KEY={key}", text, flags=re.M)
        else:
            text = text.rstrip() + f"\nHARNESS_MASTER_KEY={key}\n"
        env_path.write_text(text)
        print("HARNESS_MASTER_KEY written to .env "
              "(keep it secret; losing it locks all stored credentials)")
        return 0
    return 1


def cmd_account(args: argparse.Namespace) -> int:
    settings = _settings()

    async def _run() -> int:
        store = Store(settings.db_path)
        await store.init(settings=settings)
        if args.account_cmd == "add":
            from bot_harness.secrets import encrypt_value

            key = settings.harness_master_key
            await store.upsert_account(
                platform=args.platform, account=args.account, username=args.username,
                email=args.email or None,
                password_encrypted=encrypt_value(args.password, key) if args.password else None,
                api_token_encrypted=encrypt_value(args.api_token, key) if args.api_token else None,
            )
            print(json.dumps({"added": f"{args.platform}/{args.account}"}))
        elif args.account_cmd == "list":
            rows = await store.list_accounts(platform=args.platform or None)
            safe = [
                {k: ("••••••••" if k.endswith("_encrypted") and v else v) for k, v in r.items()}
                for r in rows
            ]
            print(json.dumps(safe, indent=2))
        elif args.account_cmd == "delete":
            ok = await store.delete_account(args.platform, args.account)
            print(json.dumps({"deleted": ok}))
            return 0 if ok else 1
        return 0

    return asyncio.run(_run())


async def _fingerprint_probe(page) -> dict:
    return await page.evaluate(
        """() => {
          const gl = document.createElement('canvas').getContext('webgl');
          let renderer = 'n/a';
          if (gl) {
            const ext = gl.getExtension('WEBGL_debug_renderer_info');
            if (ext) renderer = gl.getParameter(ext.UNMASKED_RENDERER_WEBGL);
          }
          return {
            userAgent: navigator.userAgent,
            webdriver: navigator.webdriver,
            language: navigator.language,
            languages: navigator.languages,
            hardwareConcurrency: navigator.hardwareConcurrency,
            deviceMemory: navigator.deviceMemory || null,
            timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
            screen: [screen.width, screen.height],
            plugins: navigator.plugins.length,
            webglRenderer: renderer,
          };
        }"""
    )


def cmd_fingerprint(args: argparse.Namespace) -> int:
    """Launch a browser for one account and report its fingerprint surface."""
    settings = _settings()

    async def _run() -> int:
        from bot_harness.browser.driver import BrowserDriver

        driver = BrowserDriver(settings)
        try:
            page = await driver.launch(args.platform, args.account)
            await page.goto("about:blank")
            await driver.apply_persona_mask(page)
            info = await _fingerprint_probe(page)
            persona = settings.persona_for(args.account)
            print(json.dumps({
                "account": args.account,
                "persona": persona.name,
                "expected_user_agent": persona.user_agent,
                "expected_timezone": persona.timezone_id,
                "expected_locale": persona.locale,
                **info,
            }, indent=2))
            return 0
        finally:
            await driver.close()

    return asyncio.run(_run())


def cmd_register(args: argparse.Namespace) -> int:
    """Submit registration to the durable worker."""
    settings = _settings()

    async def _run() -> int:
        from bot_harness.services.accounts import AccountService

        store = Store(settings.db_path)
        await store.init()
        result = await AccountService(settings, store).register(
            args.platform, args.account, args.username
        )
        print(json.dumps(result))
        return 0

    return asyncio.run(_run())


# ---- queue ----

def _parse_duration(value: str) -> float:
    """Parse a human duration like '90m', '6h', '1d' into seconds."""
    value = value.strip().lower()
    if value.endswith("d"):
        return float(value[:-1]) * 86400
    if value.endswith("h"):
        return float(value[:-1]) * 3600
    if value.endswith("m"):
        return float(value[:-1]) * 60
    if value.endswith("s"):
        return float(value[:-1])
    return float(value)  # bare number = seconds


def cmd_queue(args: argparse.Namespace) -> int:
    settings = _settings()

    async def _run() -> int:
        store = Store(settings.db_path)
        await store.init()
        if args.queue_cmd == "add":
            when = time.time() + args.in_minutes * 60 if args.in_minutes else time.time()
            recur_every = _parse_duration(args.recur_every) if args.recur_every else None
            recur_until = (
                time.time() + _parse_duration(args.recur_until)
                if args.recur_until else None
            )
            item_id = await store.enqueue(
                platform=args.platform, account=args.account, kind=args.kind,
                scheduled_at=when, exact_text=args.text, brief=args.brief,
                target=args.target, recur_every_seconds=recur_every,
                title=args.title,
                recur_until=recur_until,
            )
            print(json.dumps({
                "id": item_id, "scheduled_at": when,
                "recur_every_seconds": recur_every, "recur_until": recur_until,
            }))
        elif args.queue_cmd == "list":
            print(json.dumps(
                await store.list_queue(status=args.status, limit=args.limit), indent=2
            ))
        elif args.queue_cmd == "cancel":
            ok = await store.cancel_queue_item(args.id)
            print(json.dumps({"id": args.id, "cancelled": ok}))
            return 0 if ok else 1
        return 0

    return asyncio.run(_run())


def main() -> None:
    setup_logging()
    parser = argparse.ArgumentParser(prog="bot-harness")
    sub = parser.add_subparsers(dest="command", required=True)

    for name in ("run", "dry-run"):
        p = sub.add_parser(name)
        p.add_argument("--platform", default="reddit")
        p.add_argument("--account", default="default")
        p.add_argument("--goal", required=True)
        p.add_argument("--url", default="")
        p.add_argument("--max-steps", type=int, default=15)
        # Both parsers define --live (default False) so cmd_run can read it
        # unconditionally; dry-run ignores it and always plans only.
        p.add_argument("--live", action="store_true", help="override dry-run default and act")
        p.set_defaults(func=lambda a: asyncio.run(cmd_run(a)))

    sub.add_parser("status").set_defaults(func=cmd_status)
    sub.add_parser("kill").set_defaults(func=cmd_kill)

    login = sub.add_parser("login", help="Open the saved browser profile for manual sign-in")
    login.add_argument("--platform", choices=["reddit", "instagram", "tiktok"], default="reddit")
    login.add_argument("--account", required=True, help="Saved profile slug, not post destination")
    login.set_defaults(func=lambda a: asyncio.run(cmd_login(a)))

    def cmd_dashboard(_args: argparse.Namespace) -> int:
        from bot_harness.dashboard.app import run_dashboard

        run_dashboard()
        return 0

    sub.add_parser("dashboard").set_defaults(func=cmd_dashboard)

    def cmd_daemon(_args: argparse.Namespace) -> int:
        from bot_harness.daemon import main as daemon_main

        daemon_main()
        return 0

    sub.add_parser("daemon").set_defaults(func=cmd_daemon)
    sub.add_parser("worker").set_defaults(func=cmd_daemon)

    def cmd_migrate(args: argparse.Namespace) -> int:
        from bot_harness.storage.maintenance import migrate_database

        settings = _settings()
        path = Path(args.database) if args.database else settings.db_path
        result = asyncio.run(migrate_database(path, path.parent / "backups"))
        print(json.dumps(result, indent=2))
        return 0

    migration = sub.add_parser("migrate", help="Stop writers first; back up and migrate SQLite")
    migration.add_argument("--database", default="")
    migration.set_defaults(func=cmd_migrate)

    p = sub.add_parser("behavior")
    bsub = p.add_subparsers(dest="behavior_cmd", required=True)
    badd = bsub.add_parser("add")
    badd.add_argument("--name", required=True)
    badd.add_argument("--platform", default="reddit")
    badd.add_argument("--account", default="default")
    badd.add_argument("--prompt", required=True)
    badd.add_argument(
        "--target", help="required for Reddit behaviors: u/<username> or r/<subreddit>"
    )
    badd.add_argument("--start-urls", nargs="*", default=[])
    badd.add_argument("--interval", type=float, default=240.0)
    badd.add_argument("--enabled", action="store_true")
    badd.add_argument("--live", action="store_true", help="allow real actions (default dry-run)")
    badd.set_defaults(func=cmd_behavior)
    bsub.add_parser("list").set_defaults(func=cmd_behavior)
    benable = bsub.add_parser("enable")
    benable.add_argument("--name", required=True)
    benable.set_defaults(func=cmd_behavior)
    bdisable = bsub.add_parser("disable")
    bdisable.add_argument("--name", required=True)
    bdisable.set_defaults(func=cmd_behavior)

    p = sub.add_parser("queue")
    qsub = p.add_subparsers(dest="queue_cmd", required=True)
    qadd = qsub.add_parser("add")
    qadd.add_argument("--platform", default="reddit")
    qadd.add_argument("--account", default="default")
    qadd.add_argument("--kind", choices=["post", "comment", "reply"], default="post")
    qadd.add_argument("--text", help="exact text to post verbatim")
    qadd.add_argument("--title", help="exact Reddit post title (blank lets the agent choose)")
    qadd.add_argument("--brief", help="topic/persona brief; AI generates text at execution")
    qadd.add_argument("--target", help="Reddit post destination (u/name or r/name), "
                      "or target id for comment/reply")
    qadd.add_argument("--in-minutes", type=float, default=0.0,
                      help="post after N minutes (0 = now)")
    qadd.add_argument("--recur-every", help="recurrence interval, e.g. 6h, 1d, 90m")
    qadd.add_argument("--recur-until", help="stop recurring after this duration, e.g. 7d")
    qadd.set_defaults(func=cmd_queue)
    qlist = qsub.add_parser("list")
    qlist.add_argument("--status", default=None)
    qlist.add_argument("--limit", type=int, default=100)
    qlist.set_defaults(func=cmd_queue)
    qcancel = qsub.add_parser("cancel")
    qcancel.add_argument("--id", type=int, required=True)
    qcancel.set_defaults(func=cmd_queue)

    p = sub.add_parser("secrets")
    ssub = p.add_subparsers(dest="secrets_cmd", required=True)
    ssub.add_parser("init").set_defaults(func=cmd_secrets)

    p = sub.add_parser("account")
    asub = p.add_subparsers(dest="account_cmd", required=True)
    aadd = asub.add_parser("add")
    aadd.add_argument("--platform", required=True)
    aadd.add_argument("--account", default="default")
    aadd.add_argument("--username", required=True)
    aadd.add_argument("--email", default="")
    aadd.add_argument("--password", default="")
    aadd.add_argument("--api-token", default="")
    aadd.set_defaults(func=cmd_account)
    alist = asub.add_parser("list")
    alist.add_argument("--platform", default=None)
    alist.set_defaults(func=cmd_account)
    adel = asub.add_parser("delete")
    adel.add_argument("--platform", required=True)
    adel.add_argument("--account", default="default")
    adel.set_defaults(func=cmd_account)

    p = sub.add_parser("register")
    p.add_argument("--platform", required=True)
    p.add_argument("--account", required=True)
    p.add_argument("--username", default="")
    p.set_defaults(func=cmd_register)

    p = sub.add_parser("fingerprint")
    p.add_argument("--platform", default="reddit")
    p.add_argument("--account", default="default")
    p.set_defaults(func=cmd_fingerprint)

    args = parser.parse_args()
    raise SystemExit(args.func(args))


if __name__ == "__main__":
    main()
