"""Invoke the same cooperative callback from a reviewed lifecycle command."""
import os
import sys

binary = os.environ["AW_CODEX_BINARY"]
os.execv(binary, [binary, "codex-hook", "--event", sys.argv[1]])
