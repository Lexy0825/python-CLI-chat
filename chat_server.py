"""chat_server.py - server della chat (TUI Textual, solo tastiera).

Ascolta su 0.0.0.0:16161 (configurabile in config.ini o con --bind/--port).
Per l'uso su internet: inoltra la porta TCP 16161 nel router (port forwarding)
verso l'IP locale del PC server.
"""

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from chat_common import run_server  # noqa: E402

if __name__ == "__main__":
    run_server(HERE)
