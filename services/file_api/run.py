#!/usr/bin/env python3
"""Run the File API on a Unix domain socket with SO_PEERCRED stamping."""

from __future__ import annotations

import os
import sys
from pathlib import Path

# Prefer on-disk common over a stale venv site-packages copy.
_COMMON_ROOT = Path(__file__).resolve().parents[1] / "common"
if _COMMON_ROOT.is_dir():
    sys.path.insert(0, str(_COMMON_ROOT))

from marvinos_common.peercred import (  # noqa: E402
    file_api_sock_path,
    install_sock_permissions,
    peercred_http_protocol_class,
)


def main() -> None:
    import uvicorn
    from uvicorn import Config, Server

    sock = file_api_sock_path()
    sock_dir = Path(sock).parent
    sock_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(sock_dir, 0o750)
    except OSError:
        pass

    # Drop a stale socket so bind succeeds after a crash.
    try:
        if os.path.exists(sock):
            os.unlink(sock)
    except OSError:
        pass

    config = Config(
        "main:app",
        uds=sock,
        http=peercred_http_protocol_class(),
        log_level=os.environ.get("MARVINOS_FILE_API_LOG", "info"),
        timeout_keep_alive=75,
    )
    server = Server(config)

    async def _serve_and_fix_perms() -> None:
        # chmod after uvicorn creates the socket (startup race: poll briefly).
        import asyncio

        async def _fix() -> None:
            for _ in range(50):
                if os.path.exists(sock):
                    install_sock_permissions(sock)
                    return
                await asyncio.sleep(0.05)

        asyncio.create_task(_fix())
        await server.serve()

    # uvicorn.Server.serve is async; run via asyncio.
    import asyncio

    asyncio.run(_serve_and_fix_perms())


if __name__ == "__main__":
    main()
