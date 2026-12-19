"""Launch generated POSIX fixtures with the interpreter running this suite."""

import shlex
import sys


def python_launcher(executable: str) -> str:
    # Shebangs cannot quote a path containing spaces. The shell execs the
    # interpreter, which sees the exec line as a triple-quoted string.
    return (
        "#!/bin/sh\n"
        f"'''exec' {shlex.quote(executable)} \"$0\" \"$@\"\n"
        "' '''\n"
    )


PYTHON_LAUNCHER = python_launcher(sys.executable)
