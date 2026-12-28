"""`spool serve` and the administration commands. Access to the database is admin access."""

import argparse
import json
import logging
import sys
import time
from datetime import timedelta

from pydantic import ValidationError

from spool_mcp.clock import to_text
from spool_mcp.config import Settings
from spool_mcp.errors import SpoolError
from spool_mcp.models import SCOPES
from spool_mcp.services import Spool
from spool_mcp.services.retention import Deleted


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="spool", description="Spool server and administration (SPOOL_* environment)."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="run the MCP server")

    agent = commands.add_parser("agent", help="manage agents").add_subparsers(
        dest="action", required=True
    )
    add = agent.add_parser("add")
    add.add_argument("agent_id")
    add.add_argument("--name", help="display name (defaults to the ID)")
    add.add_argument("--capability", action="append", default=[], help="repeatable")
    add.add_argument(
        "--scope", action="append", choices=SCOPES, help="repeatable; default is every scope"
    )
    agent.add_parser("list")
    for action in ("enable", "disable", "pause", "resume"):
        agent.add_parser(action).add_argument("agent_id")

    grant = commands.add_parser("grant", help="let one agent reach another (default: nothing)")
    grant.add_argument("from_agent")
    grant.add_argument("to_agent")
    grant.add_argument("--message", action="store_true", help="may send messages")
    grant.add_argument("--delegate", action="store_true", help="may assign tasks")
    grant.add_argument("--both-ways", action="store_true")
    grant.add_argument("--revoke", action="store_true", help="remove the permission")

    token = commands.add_parser("token", help="local development credentials").add_subparsers(
        dest="action", required=True
    )
    issue = token.add_parser("issue")
    issue.add_argument("agent_id")
    issue.add_argument("--days", type=int, help="expire after this many days")
    token.add_parser("revoke").add_argument("agent_id")

    oauth = commands.add_parser("oauth", help="map OAuth identities to agents").add_subparsers(
        dest="action", required=True
    )
    bind = oauth.add_parser("bind")
    bind.add_argument("agent_id")
    bind.add_argument("--subject", required=True, help="the token's sub claim")
    client = bind.add_mutually_exclusive_group(required=True)
    client.add_argument("--client-id", help="the token's client_id, azp or cid claim")
    client.add_argument(
        "--any-client", action="store_true", help="accept every OAuth client of this subject"
    )
    oauth.add_parser("unbind").add_argument("agent_id")

    delete = commands.add_parser("delete", help="permanently delete content").add_subparsers(
        dest="action", required=True
    )
    delete.add_parser("message").add_argument("item_id")
    task = delete.add_parser("task", help="also deletes the messages about it")
    task.add_argument("item_id")
    task.add_argument("--force", action="store_true", help="even if it is not finished")
    commands.add_parser("purge", help="apply the retention periods now")

    commands.add_parser("metrics", help="operational counters")
    audit = commands.add_parser("audit", help="recent audit entries (never message content)")
    audit.add_argument("--limit", type=int, default=50)
    return parser


def _serve(spool: Spool) -> None:
    # Imported here so that administration commands start quickly.
    import uvicorn

    from spool_mcp.server import build_app

    settings = spool.settings
    # Again: importing FastMCP installs its own log handlers.
    _configure_logging(settings.log_level)
    spool.retention.apply()
    logging.getLogger("spool_mcp").info(
        "serving %s (auth=%s)", settings.resource_url, settings.auth_mode
    )
    uvicorn.run(
        build_app(spool),
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level,
        log_config=None,
        # Forwarded headers are not trusted: the public URL comes from configuration.
        proxy_headers=False,
    )


def _report(deleted: Deleted) -> None:
    print(f"deleted {deleted.messages} message(s) and {deleted.tasks} task(s)")


def _admin(spool: Spool, args: argparse.Namespace) -> None:
    registry = spool.registry
    match args.command, getattr(args, "action", None):
        case "agent", "add":
            agent = registry.add_agent(
                args.agent_id, args.name or args.agent_id, args.capability, args.scope
            )
            print(f"added {agent.id}")
        case "agent", "list":
            for agent in registry.agents():
                state = "enabled" if agent.enabled else "disabled"
                if not agent.accepting_work:
                    state += ", paused"
                seen = to_text(agent.last_seen_at) if agent.last_seen_at else "never"
                print(f"{agent.id}\t{agent.display_name}\t{state}\tlast seen {seen}")
        case "agent", ("enable" | "disable") as action:
            registry.update_agent(args.agent_id, enabled=action == "enable")
            print(f"{action}d {args.agent_id}")
        case "agent", ("pause" | "resume") as action:
            registry.update_agent(args.agent_id, accepting_work=action == "resume")
            print(f"{action}d {args.agent_id}")
        case "grant", _:
            chosen = args.message or args.delegate
            message = not args.revoke and (args.message or not chosen)
            delegate = not args.revoke and (args.delegate or not chosen)
            pairs = [(args.from_agent, args.to_agent)]
            if args.both_ways:
                pairs.append((args.to_agent, args.from_agent))
            for source, target in pairs:
                registry.grant(source, target, message=message, delegate=delegate)
                print(f"{source} -> {target}: message={message} delegate={delegate}")
        case "token", "issue":
            ttl = None if args.days is None else timedelta(days=args.days)
            # The only place a secret is printed; only its hash is kept.
            print(registry.issue_token(args.agent_id, ttl))
        case "token", "revoke":
            print(f"revoked {registry.revoke_tokens(args.agent_id)} token(s)")
        case "oauth", "bind":
            issuer = spool.settings.oauth_issuer
            if not issuer:
                raise SystemExit("set SPOOL_OAUTH_ISSUER to the trusted issuer first")
            registry.bind_identity(args.agent_id, issuer, args.subject, args.client_id)
            print(f"bound to {args.agent_id}")
        case "oauth", "unbind":
            print(f"removed {registry.unbind_identities(args.agent_id)} binding(s)")
        case "delete", "message":
            _report(spool.retention.delete_message(args.item_id))
        case "delete", "task":
            _report(spool.retention.delete_task(args.item_id, force=args.force))
        case "purge", _:
            _report(spool.retention.apply())
        case "metrics", _:
            spool.tasks.sweep()
            print(json.dumps(registry.metrics(), indent=2))
        case "audit", _:
            for entry in registry.audit_log(args.limit):
                print(entry.model_dump_json())


def _configure_logging(level: str) -> None:
    """One handler and UTC timestamps for Spool, FastMCP and uvicorn."""
    logging.Formatter.converter = time.gmtime
    logging.basicConfig(
        level=level.upper(), format="%(asctime)sZ %(levelname)s %(name)s %(message)s"
    )
    # Protocol libraries can log payloads at debug level, so they never go below info.
    floor = max(logging.INFO, logging.getLogger().level)
    for name in ("mcp", "fastmcp"):
        library = logging.getLogger(name)
        library.handlers.clear()
        library.propagate = True
        library.setLevel(floor)


def main(argv: list[str] | None = None) -> None:
    args = _parser().parse_args(argv)
    try:
        settings = Settings.from_env()
    except ValidationError as error:
        sys.exit(f"invalid configuration: {error}")
    _configure_logging(settings.log_level)
    spool = Spool(settings)
    try:
        if args.command == "serve":
            _serve(spool)
        else:
            _admin(spool, args)
    except SpoolError as error:
        sys.exit(f"error: {error.message}")


if __name__ == "__main__":
    main()
