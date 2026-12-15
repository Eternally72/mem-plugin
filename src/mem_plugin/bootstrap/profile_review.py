"""Review versioned L3 inferences locally, outside the model's tool surface."""

import argparse
import json

from mem_plugin.bootstrap.container import create_note_service
from mem_plugin.config.settings import ConfigurationError, load_environment, load_settings
from mem_plugin.engine.errors import MemoryError
from mem_plugin.engine.models import AccessContext


def main(argv=None, *, environ=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", default="default")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    for action in ("confirm", "reject"):
        review = actions.add_parser(action)
        review.add_argument("id")
        review.add_argument("version", type=int)
    args = parser.parse_args(argv)
    try:
        env = load_environment(environ=environ)
        settings = load_settings(environ=env)
        if args.namespace not in settings.namespaces:
            parser.error("namespace is not authorized")
        access = AccessContext(
            settings.user_id, settings.agent_id, args.namespace, settings.domains
        )
        with create_note_service(settings.database_url, use_models=False, environ=env) as memory:
            if args.action == "list":
                for note in memory.pending_profiles(access):
                    version = memory.version(access, note.id, note.version)
                    print(
                        json.dumps(
                            {
                                "id": str(note.id),
                                "version": note.version,
                                "content": note.content,
                                "source_ids": [str(key) for key in version.atomic_source_ids],
                            },
                            ensure_ascii=False,
                        )
                    )
                return
            memory.feedback(access, args.id, args.action, expected_version=args.version)
            print(json.dumps({"id": args.id, "version": args.version, "action": args.action}))
    except (ConfigurationError, MemoryError) as exc:
        parser.exit(1, str(exc) + "\n")
