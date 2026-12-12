"""Production ASGI console: private Unix socket, SSH/OS authorization, no TCP access.

Run only using the reviewed UDS service. The parent socket directory must be
0700 and owned by root/the service UID. Nothing is bound or modified on import.
"""
import os
from pathlib import Path

from arena.registration_admin import create_admin_app

if os.getenv('KLADOS_ADMIN_PASSWORD_FILE'):
    raise ValueError('Production administration uses SSH authorization, not a password file')
raw_port=os.getenv('KLADOS_ADMIN_PORT','18082')
if not raw_port.isascii() or not raw_port.isdecimal():
    raise ValueError('Invalid private admin port')
directory=Path(os.getenv('KLADOS_ADMIN_SOCKET_DIRECTORY','/run/kw-admin'))
if not directory.is_absolute():
    raise ValueError('An absolute private admin socket directory is required')
app=create_admin_app(transport='uds',port=int(raw_port),socket_directory=directory)
