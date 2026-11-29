"""Render one untrusted payload and exit (run as a script by untrusted_render.py).

An LLM-written payload can still ask for more memory or time than anyone
predicted, so it is drawn here, in a child process that caps its own address
memory and CPU time before anything heavy is imported. The parent also enforces
a wall-clock timeout and kills this process when it is over.

Protocol: a JSON job on stdin; PNG bytes on stdout and exit 0, or exit 2 with
`ERROR: <reason>` on stderr for a refusal, exit 3 when memory ran out.
The memory cap is not enforced on every platform (macOS ignores RLIMIT_AS); the parent's
timeout and RLIMIT_CPU still apply there.
"""

import contextlib
import os
import sys
import types

DATA_BYTES = 1024 * 1024 * 1024
ADDRESS_SPACE_BYTES = 1536 * 1024 * 1024
CPU_SECONDS = 15


def _limit_resources() -> None:
    try:
        import resource
    except ImportError:  # not a POSIX platform: the parent's timeout is all there is
        return
    # On Linux the data segment (heap and private mappings) is the number that tracks real
    # memory; the address space also counts shared libraries and thread stacks. Elsewhere a
    # best-effort address-space cap (macOS ignores it).
    memory = (
        ("RLIMIT_DATA", DATA_BYTES, DATA_BYTES)
        if sys.platform.startswith("linux")
        else ("RLIMIT_AS", ADDRESS_SPACE_BYTES, ADDRESS_SPACE_BYTES)
    )
    for name, soft, hard in (memory, ("RLIMIT_CPU", CPU_SECONDS, CPU_SECONDS + 1)):
        with contextlib.suppress(AttributeError, ValueError, OSError):  # not supported here
            resource.setrlimit(getattr(resource, name), (soft, hard))


def _import_core() -> types.ModuleType:
    """The shared modules, without importing the integration (and so Home Assistant)."""
    here = os.path.dirname(os.path.abspath(__file__))
    # The script directory holds a types.py that must not shadow the standard one.
    sys.path[:] = [p for p in sys.path if os.path.abspath(p or ".") != here]
    package = types.ModuleType("ble_esl_core")
    package.__path__ = [here]
    sys.modules["ble_esl_core"] = package
    import importlib

    return importlib.import_module("ble_esl_core.render_core")


def main() -> int:
    _limit_resources()  # before PIL and imagespec are imported
    import json
    import ssl

    try:
        job = json.loads(sys.stdin.buffer.read())
        core = _import_core()
        from ble_esl_core import payload_limits, safe_images
        from imagespec import RenderError

        cafile = job.get("cafile")
        safe_images.client_context = lambda: ssl.create_default_context(cafile=cafile)
        canvas = (int(job["width"]), int(job["height"]))
        if int(job.get("rotate", 0)) % 180:
            canvas = canvas[::-1]
        try:
            if job.get("validate", True):  # the parent always asks; tests of the limits do not
                payload_limits.validate_untrusted_payload(job["payload"], True, canvas)
            png = core.render_untrusted_job(job)
        except (RenderError, ValueError) as err:
            # imagespec reports an element's MemoryError as a RenderError.
            if isinstance(err.__cause__ or err.__context__, MemoryError) or "MemoryError" in str(
                err
            ):
                sys.stderr.write("ERROR: the render ran out of memory\n")
                return 3
            sys.stderr.write(f"ERROR: {err}\n")
            return 2
    except MemoryError:
        sys.stderr.write("ERROR: the render ran out of memory\n")
        return 3
    except Exception as err:
        sys.stderr.write(f"ERROR: {type(err).__name__}: {err}\n")
        return 2
    sys.stdout.buffer.write(png)
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
