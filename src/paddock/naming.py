"""The command name printed in help, usage and hint text."""
import os

DEFAULT = "paddock"


def cli_name():
    """`paddock`, or the CLI that wraps it: PD_CLI_NAME, which run.main(prog=...) sets. Paths such as
    ~/.config/paddock and the package name on PyPI keep the real name."""
    return os.environ.get("PD_CLI_NAME") or DEFAULT


def named(text):
    """Text written for `paddock` (HELP, USAGE) with the command renamed."""
    name = cli_name()
    return text if name == DEFAULT else text.replace(DEFAULT, name)
