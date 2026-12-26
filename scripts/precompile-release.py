"""Generate checked-hash bytecode for cold imports in a new, private release."""
import hashlib
import importlib
import importlib.util
import json
import os
from pathlib import Path
import py_compile
import sys


def offline(event, args):
    if event in {"socket.connect", "socket.bind", "socket.getaddrinfo", "subprocess.Popen"}:
        raise RuntimeError("Release precompilation is import-only")


def precompile(backend, sources):
    cache = Path(sys.pycache_prefix)
    if not sys.dont_write_bytecode or cache != backend.parent / "bc" or any(cache.iterdir()):
        raise ValueError("Expected a fresh private bytecode directory")
    sys.addaudithook(offline)
    sys.path.insert(0, str(backend))
    # No production dotenv, database connection, server or ASGI lifespan.
    for module in ("app.main", "app.runtime_security", "app.projectx_access",
                   "app.services.probabilistic_observation", "uvicorn"):
        importlib.import_module(module)
    imported = {Path(name) for module in tuple(sys.modules.values())
                if (name := getattr(module, "__file__", None)) and name.endswith(".py")}
    generated = {}
    for source in sorted(imported):
        if not source.is_relative_to(backend):
            continue
        name = source.relative_to(backend).as_posix()
        if source.resolve() != source or name not in sources:
            raise ValueError("Unverified Python input to precompilation")
        data = source.read_bytes()
        if hashlib.sha256(data).hexdigest() != sources[name]:
            raise ValueError("Python input changed during precompilation")
        target = Path(importlib.util.cache_from_source(str(source)))
        if not target.resolve().is_relative_to(cache):
            raise ValueError("Bytecode path escaped candidate cache")
        # Leave room for the atomic write suffix and Windows PowerShell ACLs.
        # Longer paths still import from the verified source at runtime.
        if os.name == "nt" and len(str(target)) > 236:
            continue
        py_compile.compile(str(source), cfile=str(target), doraise=True,
                           invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
        compiled = target.read_bytes()
        header = importlib.util.MAGIC_NUMBER + (3).to_bytes(4, "little") + importlib.util.source_hash(data)
        if compiled[:16] != header:
            raise ValueError("Invalid checked-hash bytecode")
        generated[target.relative_to(backend.parent).as_posix()] = hashlib.sha256(compiled).hexdigest()
    if not generated:
        raise ValueError("No startup bytecode generated")
    return generated


if __name__ == "__main__":
    print(json.dumps(precompile(Path(__file__).resolve().parents[1] / "backend", json.load(sys.stdin))))
