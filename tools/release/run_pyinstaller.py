"""Run PyInstaller; on Python 3.10.0 first apply the upstream dis fix.

Python 3.10.0's dis._unpack_opargs does not reset extended_arg after an
argument-less opcode (bpo-45757, fixed in 3.10.1), so PyInstaller's bytecode
scan crashes with "IndexError: tuple index out of range". The Xag-Server venv
is 3.10.0 and its flockwave packages need Python < 3.11 from a private index,
so we patch dis for the duration of the build only. The built exe never uses
this code.
"""

import sys

if sys.version_info[:3] == (3, 10, 0):
    import dis

    def _unpack_opargs(code):  # copy of Python 3.10.1's version
        extended_arg = 0
        for i in range(0, len(code), 2):
            op = code[i]
            if op >= dis.HAVE_ARGUMENT:
                arg = code[i + 1] | extended_arg
                extended_arg = (arg << 8) if op == dis.EXTENDED_ARG else 0
            else:
                arg = None
                extended_arg = 0
            yield (i, op, arg)

    dis._unpack_opargs = _unpack_opargs

from PyInstaller.__main__ import run  # noqa: E402

run(sys.argv[1:])
