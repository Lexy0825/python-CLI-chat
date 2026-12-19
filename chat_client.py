"""chat_client.py - client della chat (TUI Textual, solo tastiera).

L'IP del server si legge da config.ini (sezione [client], chiave ip_server),
oppure dalla variabile d'ambiente CHAT_IP_SERVER, oppure dall'opzione --ip.
"""

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from chat_common import run_client  # noqa: E402

if __name__ == "__main__":
    run_client(HERE)
