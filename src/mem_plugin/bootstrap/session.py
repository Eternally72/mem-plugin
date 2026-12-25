"""Host-only session import and profile decisions. Never exposed as Agent tools."""

import argparse
import json
import sys
from dataclasses import asdict

from mem_plugin.bootstrap.container import create_note_service
from mem_plugin.config.settings import ConfigurationError, load_environment, load_settings
from mem_plugin.engine.errors import MemoryError
from mem_plugin.engine.models import AccessContext
from mem_plugin.infrastructure.user_profile import UserProfileFile


def main(argv=None, *, environ=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", default="default")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("profiles")
    capture = actions.add_parser("capture", help="Read one authorized JSON session from stdin")
    capture.add_argument(
        "--extract", action="store_true", help="Send user turns to the configured LLM"
    )
    actions.add_parser("declare").add_argument("signal")
    for action in ("confirm", "reject"):
        actions.add_parser(action).add_argument("profile_id")
    args = parser.parse_args(argv)
    try:
        env = load_environment(environ=environ)
        settings = load_settings(environ=env)
        if args.namespace not in settings.namespaces:
            parser.error("namespace is not authorized")
        access = AccessContext(
            settings.user_id, settings.agent_id, args.namespace, settings.domains
        )
        extract = args.action == "capture" and args.extract
        with create_note_service(settings.database_url, use_models=extract, environ=env) as memory:
            if args.action == "profiles":
                markdown = UserProfileFile(settings.user_profile_path).read()
                data = [
                    asdict(item) | {"active": item.active}
                    for item in memory.profiles(access, user_text=markdown)
                ]
            elif args.action == "declare":
                data = {"id": memory.declare(access, args.signal).id}
            elif args.action == "capture":
                try:
                    body = json.loads(sys.stdin.read(128001))
                except (ValueError, RecursionError):
                    parser.error("invalid session JSON")
                if (
                    not isinstance(body, dict)
                    or set(body)
                    != ({"session_id", "turns"} if extract else {"session_id", "turns", "episodes"})
                    or (not extract and not isinstance(body["episodes"], list))
                ):
                    parser.error("expected session_id, turns and either episodes or --extract")
                cards = memory.consolidate(access, **body)
                data = [{"id": node.id, "version": node.version} for node in cards]
            else:
                memory.review_profile(access, args.profile_id, args.action)
                data = {"id": args.profile_id, "action": args.action}
            print(json.dumps(data, ensure_ascii=False, default=str))
    except (ConfigurationError, MemoryError) as exc:
        parser.exit(1, str(exc) + "\n")
