"""Keep the historical API command while adding a single local startup command."""

import sys


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "start":
        from mem_plugin.bootstrap.runtime import main as run

        return run(args[1:])
    if args and args[0] == "credentials":
        from mem_plugin.bootstrap.credentials import main as credentials

        return credentials(args[1:])
    if args and args[0] == "session":
        from mem_plugin.bootstrap.session import main as session

        return session(args[1:])
    if args and args[0] == "profile-review":
        from mem_plugin.bootstrap.profile_review import main as profile_review

        return profile_review(args[1:])
    if args and args[0] == "reembed":
        from mem_plugin.bootstrap.reembed import main as reembed

        return reembed(args[1:])
    from mem_plugin.bootstrap.api import main as api

    return api(args)
