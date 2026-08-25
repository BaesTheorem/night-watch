/* Embedded-interpreter shim so Night Watch daemons show their own name in
 * Activity Monitor instead of "Python".
 *
 * Homebrew's framework Python re-execs into Python.app/Contents/MacOS/Python,
 * so symlinks and argv[0] tricks can't rename the process. This binary runs
 * the interpreter in-process (no re-exec), and macOS names the process after
 * the executable file. Compiled into .venv/bin/ next to pyvenv.cfg, CPython's
 * getpath resolves the venv exactly as if it were .venv/bin/python.
 *
 * Build (see install.sh): one binary, hardlinked once per daemon name.
 */
#include <Python.h>

int main(int argc, char *argv[]) {
    return Py_BytesMain(argc, argv);
}
