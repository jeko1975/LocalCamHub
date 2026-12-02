# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Lancia i test dell'integrazione HA. Su Linux equivale a `python -m pytest`.

Home Assistant non gira su Windows: qui, SOLO per i test, si forniscono moduli
finti per fcntl/resource (usati dal runner di HA, non dall'integrazione) e si
disattiva il blocco dei socket di pytest-socket, che su Windows impedisce anche
il socketpair interno del ciclo asyncio. I test parlano solo con 127.0.0.1.
"""
import sys
import types

if sys.platform == "win32":
    fcntl = types.ModuleType("fcntl")
    fcntl.LOCK_EX, fcntl.LOCK_NB, fcntl.LOCK_UN = 2, 4, 8
    fcntl.flock = lambda *args: None
    sys.modules.setdefault("fcntl", fcntl)
    resource = types.ModuleType("resource")
    resource.RLIMIT_NOFILE = 7
    resource.getrlimit = lambda _key: (8192, 8192)
    resource.setrlimit = lambda *args: None
    sys.modules.setdefault("resource", resource)

import pytest  # noqa: E402

if sys.platform == "win32":
    import pytest_socket  # noqa: E402

    pytest_socket.disable_socket = lambda *args, **kwargs: None
    pytest_socket.socket_allow_hosts = lambda *args, **kwargs: None

raise SystemExit(pytest.main(sys.argv[1:]))
