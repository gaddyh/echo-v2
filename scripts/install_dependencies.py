"""Install the pinned Echo dependencies, optionally authenticating to GuardMyTeen."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping

_TOKEN = "GUARDMYTEEN_REPO_TOKEN"
_CREDENTIAL = "credential.https://github.com/gaddyh/guardmyteen_ai.git"
_HELPER = """!f() {
    [ "$1" = get ] || return 0
    protocol= host= path=
    while IFS= read -r line && [ -n "$line" ]; do
        case "$line" in
            protocol=*) protocol=${line#protocol=} ;;
            host=*) host=${line#host=} ;;
            path=*) path=${line#path=} ;;
        esac
    done
    [ "$protocol" = https ] && [ "$host" = github.com ] &&
        [ "$path" = gaddyh/guardmyteen_ai.git ] || return 0
    printf 'username=x-access-token\npassword=%s\n' "$GUARDMYTEEN_REPO_TOKEN"
}; f"""


def install_environment(source: Mapping[str, str]) -> dict[str, str]:
    env = dict(source)
    if not env.get(_TOKEN):
        return env

    entries = [
        (f"{_CREDENTIAL}.helper", ""),
        (f"{_CREDENTIAL}.useHttpPath", "true"),
        (f"{_CREDENTIAL}.helper", _HELPER),
    ]
    count = int(env.get("GIT_CONFIG_COUNT", "0"))
    for offset, (key, value) in enumerate(entries, start=count):
        env[f"GIT_CONFIG_KEY_{offset}"] = key
        env[f"GIT_CONFIG_VALUE_{offset}"] = value
    env["GIT_CONFIG_COUNT"] = str(count + len(entries))
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("extra", choices=("dev", "prod"))
    args = parser.parse_args()
    os.execve(
        sys.executable,
        [sys.executable, "-m", "pip", "install", "-e", f".[{args.extra}]"],
        install_environment(os.environ),
    )


if __name__ == "__main__":
    main()
