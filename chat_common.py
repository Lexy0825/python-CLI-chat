"""chat_common.py - nucleo condiviso della chat (protocollo TCP, Sixel, TUI Textual).

Usato da chat_server.py e chat_client.py delle versioni chat_Lan e chat_internet.
Protocollo: un oggetto JSON per riga (newline-delimited JSON) su TCP.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import configparser
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Footer, Input, Static

try:
    from textual_image.widget import SixelImage
except Exception:  # textual-image non installato: si usa la modalita' con Invio
    SixelImage = None  # type: ignore[assignment]

PORT_DEFAULT = 16161
CHUNK_SIZE = 32 * 1024
BAR_WIDTH = 20
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
PLACEHOLDER_HOSTS = {"", "IL_TUO_IP_PUBBLICO", "CHANGE_ME", "TUO_IP", "IP_SERVER"}
ACCENT = "#00d7d7"
DIM = "#8a8a8a"

NICK_COLORS = [
    "#00d7d7", "#ff5f87", "#87d75f", "#ffd75f", "#af87ff", "#5fafff",
    "#ff875f", "#5fd7af", "#d787d7", "#87d7ff", "#ffafaf", "#d7d75f",
]


def nick_color(nickname: str, ip: str = "") -> str:
    """Colore stabile per ogni utente (stesso nickname+IP = stesso colore)."""
    data = f"{nickname}|{ip}".encode("utf-8", "ignore")
    h = 0
    for b in data:
        h = (h * 31 + b) & 0xFFFFFFFF
    return NICK_COLORS[h % len(NICK_COLORS)]


def progress_bar(done: int, total: int) -> tuple[str, int]:
    ratio = 1.0 if total <= 0 else max(0.0, min(1.0, done / total))
    filled = int(round(BAR_WIDTH * ratio))
    return "█" * filled + "░" * (BAR_WIDTH - filled), int(round(ratio * 100))


def progress_bar_str(label: str, done: int, total: int) -> str:
    bar, pct = progress_bar(done, total)
    return f"{label} {bar} {pct}%"


def parse_send_files(text: str) -> str | None:
    """Estrae il percorso da /send_files o /send_file (case-insensitive). None se non e' il comando."""
    low = text.lower()
    for cmd in ("/send_files", "/send_file"):
        if low == cmd or low.startswith(cmd + " "):
            arg = text[len(cmd):].strip()
            if len(arg) >= 2 and arg.startswith("<") and arg.endswith(">"):
                arg = arg[1:-1].strip()
            return arg
    return None


# ---------------------------------------------------------------------------
# Configurazione
# ---------------------------------------------------------------------------

def load_config(folder: Path) -> configparser.ConfigParser:
    cp = configparser.ConfigParser()
    cp.read(folder / "config.ini", encoding="utf-8")
    return cp


def config_value(cp: configparser.ConfigParser, section: str, key: str, default: str = "") -> str:
    try:
        return cp.get(section, key).strip()
    except Exception:
        return default


def is_image_name(name: str) -> bool:
    return Path(name).suffix.lower() in IMAGE_EXT


def format_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    if size < 1024 * 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    return f"{size / (1024 * 1024 * 1024):.2f} GB"


def sanitize_relpath(raw: str) -> str | None:
    """Rende un percorso relativo sicuro (niente '..', niente unita' disco)."""
    p = str(raw).replace("\\", "/").strip()
    parts = [x for x in p.split("/") if x not in ("", ".", "..")]
    if parts and re.match(r"^[A-Za-z]:$", parts[0]):
        parts = parts[1:]
    parts = [re.sub(r'[<>:"|?*\x00-\x1f]', "_", x).strip() for x in parts]
    parts = [x for x in parts if x and x not in (".", "..")]
    if not parts:
        return None
    return "/".join(parts)


def safe_dirname(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name)).strip(" .")
    return cleaned[:40] or "anonimo"


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    i = 2
    while True:
        cand = path.with_name(f"{stem}-{i}{suffix}")
        if not cand.exists():
            return cand
        i += 1


def encode_frame(obj: dict) -> bytes:
    return (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")


FILE_META_KEYS = (
    "file_id", "path", "size", "sender_nick", "sender_ip", "ts",
    "batch_id", "batch_label", "batch_count", "batch_all_images",
)


def file_summary(meta: dict) -> dict:
    return {k: meta.get(k) for k in FILE_META_KEYS}


# ---------------------------------------------------------------------------
# Sixel: rilevamento supporto + conversione tramite img_inshell
# ---------------------------------------------------------------------------

def _da1_has_sixel(response: str) -> bool:
    attrs = response.strip("?c").split(";")
    return "4" in attrs


def _detect_windows() -> bool | None:
    if os.name != "nt":
        return None
    try:
        import ctypes
        import msvcrt
        from ctypes import wintypes

        k32 = ctypes.windll.kernel32
        h_in = k32.GetStdHandle(-10)
        h_out = k32.GetStdHandle(-11)
        mode_in = wintypes.DWORD()
        mode_out = wintypes.DWORD()
        if not k32.GetConsoleMode(h_in, ctypes.byref(mode_in)):
            return None
        if not k32.GetConsoleMode(h_out, ctypes.byref(mode_out)):
            return None
        ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
        ENABLE_VIRTUAL_TERMINAL_INPUT = 0x0200
        k32.SetConsoleMode(h_out, mode_out.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING)
        raw_in = (mode_in.value & ~0x0007) | ENABLE_VIRTUAL_TERMINAL_INPUT
        k32.SetConsoleMode(h_in, raw_in)
        try:
            while msvcrt.kbhit():
                msvcrt.getwch()
            sys.stdout.write("\x1b[c")
            sys.stdout.flush()
            buf = ""
            end = time.monotonic() + 0.45
            while time.monotonic() < end:
                if msvcrt.kbhit():
                    ch = msvcrt.getwch()
                    if ch in ("\x00", "\xe0"):
                        if msvcrt.kbhit():
                            msvcrt.getwch()
                        continue
                    buf += ch
                    m = re.search(r"\?[\d;]*c", buf)
                    if m:
                        return _da1_has_sixel(m.group(0))
                else:
                    time.sleep(0.01)
            return None
        finally:
            k32.SetConsoleMode(h_in, mode_in.value)
            k32.SetConsoleMode(h_out, mode_out.value)
    except Exception:
        return None


def _detect_posix() -> bool | None:
    if os.name == "nt":
        return None
    try:
        import select
        import termios
        import tty

        fd_in = sys.stdin.fileno()
        if not os.isatty(fd_in):
            return None
        old = termios.tcgetattr(fd_in)
        tty.setraw(fd_in)
        try:
            sys.stdout.write("\x1b[c")
            sys.stdout.flush()
            buf = ""
            end = time.monotonic() + 0.45
            while time.monotonic() < end:
                r, _, _ = select.select([fd_in], [], [], max(0.0, end - time.monotonic()))
                if not r:
                    break
                buf += os.read(fd_in, 64).decode("latin1")
                m = re.search(r"\?[\d;]*c", buf)
                if m:
                    return _da1_has_sixel(m.group(0))
            return None
        finally:
            termios.tcsetattr(fd_in, termios.TCSADRAIN, old)
    except Exception:
        return None


def _sixel_env_hint() -> bool:
    env = os.environ
    if env.get("WT_SESSION"):
        return True  # Windows Terminal moderno (>= 1.22) supporta Sixel
    if env.get("TERM_PROGRAM", "").lower() in ("wezterm", "contour", "foot"):
        return True
    term = env.get("TERM", "").lower()
    return any(k in term for k in ("sixel", "foot", "mlterm", "yaft", "contour"))


def detect_sixel_support() -> bool:
    """Interroga il terminale (DA1, attributo 4 = Sixel) e ripiega su euristiche.

    Override manuale: variabile d'ambiente CHAT_SIXEL=1 oppure CHAT_SIXEL=0.
    """
    override = os.environ.get("CHAT_SIXEL", "").strip().lower()
    if override in ("1", "true", "yes", "on"):
        return True
    if override in ("0", "false", "no", "off"):
        return False
    for fn in (_detect_windows, _detect_posix):
        res = fn()
        if res is not None:
            return res
    return _sixel_env_hint()


def find_img_inshell(folder: Path) -> Path | None:
    candidates: list[Path] = []
    env_dir = os.environ.get("IMG_INSHELL", "").strip()
    if env_dir:
        candidates.append(Path(env_dir))
    cp = load_config(folder)
    cfg_dir = config_value(cp, "sixel", "img_inshell_dir", "")
    if cfg_dir:
        candidates.append(Path(cfg_dir))
    here = Path(__file__).resolve()
    candidates.append(here.parents[3] / "SideProject" / "img_inshell")
    candidates.append(Path.home() / "Documents" / "Projects" / "SideProject" / "img_inshell")
    for c in candidates:
        if (c / "img2bin.exe").is_file() and (c / "bin2sixel.exe").is_file():
            return c
        if (c / "img2bin").is_file() and (c / "bin2sixel").is_file():
            return c
    return None


def _tool(base: Path, name: str) -> Path:
    exe = base / (name + ".exe")
    return exe if exe.is_file() else base / name


def encode_sixel(image_path: Path, folder: Path, max_width: int = 800) -> bytes | None:
    """PNG/JPG -> img2bin -> .bin -> bin2sixel -> sequenza Sixel (bytes)."""
    base = find_img_inshell(folder)
    if base is None:
        return None
    img2bin = _tool(base, "img2bin")
    bin2sixel = _tool(base, "bin2sixel")
    try:
        with tempfile.TemporaryDirectory(prefix="chat_sixel_") as td:
            bin_path = Path(td) / "image.bin"
            r1 = subprocess.run(
                [str(img2bin), str(image_path), str(bin_path), str(max_width)],
                capture_output=True, timeout=60,
            )
            if r1.returncode != 0 or not bin_path.is_file():
                return None
            r2 = subprocess.run([str(bin2sixel), str(bin_path)], capture_output=True, timeout=60)
            if r2.returncode != 0 or not r2.stdout:
                return None
            return r2.stdout
    except Exception:
        return None


def pre_probe_terminal() -> None:
    """Mette in cache la dimensione della cella (textual-image) prima che Textual usi lo stdin."""
    try:
        from textual_image._terminal import get_cell_size

        get_cell_size()
    except Exception:
        pass


def wait_for_key() -> None:
    try:
        if os.name == "nt":
            import msvcrt

            while True:
                ch = msvcrt.getwch()
                if ch in ("\x00", "\xe0"):
                    if msvcrt.kbhit():
                        msvcrt.getwch()
                    continue
                return
        import termios
        import tty

        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        tty.setraw(fd)
        try:
            sys.stdin.read(1)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
    except Exception:
        try:
            input()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Albero dei file
# ---------------------------------------------------------------------------

def render_tree(paths: list[str]) -> list[str]:
    root: dict[str, Any] = {}
    for p in sorted(set(paths)):
        node = root
        for part in p.split("/"):
            node = node.setdefault(part, {})
    lines: list[str] = []

    def walk(node: dict[str, Any], prefix: str) -> None:
        items = sorted(node.items(), key=lambda kv: (len(kv[1]) == 0, kv[0].lower()))
        for i, (name, child) in enumerate(items):
            last = i == len(items) - 1
            lines.append(prefix + ("└── " if last else "├── ") + name + ("/" if child else ""))
            if child:
                walk(child, prefix + ("    " if last else "│   "))

    walk(root, "")
    return lines


# ---------------------------------------------------------------------------
# Server di rete
# ---------------------------------------------------------------------------

def generate_admin_code(length: int = 6) -> str:
    import random
    import string

    return "".join(random.choices(string.ascii_uppercase + string.digits, k=length))


@dataclass
class Peer:
    cid: str
    conn: socket.socket
    addr: tuple
    nickname: str = ""
    out: "queue.Queue[dict | None]" = field(default_factory=queue.Queue)
    alive: bool = True


class ChatServer:
    def __init__(self, host: str, port: int, on_event: Callable, admin_code: str | None = None):
        self.host = host
        self.port = port
        self.on_event = on_event
        self.admin_code = admin_code or generate_admin_code()
        self.lock = threading.RLock()
        self.clients: dict[str, Peer] = {}
        self.banned_ips: set[str] = set()
        self.history: list[dict] = []
        self.files: list[dict] = []
        self.active: dict[str, dict] = {}
        self.listen_sock: socket.socket | None = None
        self.running = False

    # ---- eventi verso la UI ----
    def emit(self, kind: str, payload: Any = None) -> None:
        try:
            self.on_event(kind, payload)
        except Exception:
            pass

    def start(self) -> None:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((self.host, self.port))
        s.listen(16)
        self.listen_sock = s
        self.running = True
        threading.Thread(target=self._accept_loop, daemon=True).start()

    def stop(self) -> None:
        self.running = False
        try:
            if self.listen_sock:
                self.listen_sock.close()
        except OSError:
            pass
        with self.lock:
            peers = list(self.clients.values())
        for p in peers:
            p.alive = False
            try:
                p.conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                p.conn.close()
            except OSError:
                pass

    def participants(self) -> list[dict]:
        with self.lock:
            return [
                {"nickname": p.nickname, "ip": p.addr[0], "port": p.addr[1]}
                for p in self.clients.values()
                if p.nickname
            ]

    def files_snapshot(self) -> list[dict]:
        with self.lock:
            return [dict(f) for f in self.files]

    def _send(self, peer: Peer, obj: dict) -> None:
        if peer.alive:
            peer.out.put(obj)

    def _broadcast(self, obj: dict, exclude: str | None = None) -> None:
        with self.lock:
            peers = list(self.clients.values())
        for p in peers:
            if p.alive and p.cid != exclude:
                p.out.put(obj)

    def _accept_loop(self) -> None:
        assert self.listen_sock is not None
        while self.running:
            try:
                conn, addr = self.listen_sock.accept()
            except OSError:
                break
            ip = addr[0]
            with self.lock:
                banned = ip in self.banned_ips
            if banned:
                try:
                    conn.sendall(encode_frame({"type": "banned"}))
                except OSError:
                    pass
                try:
                    conn.close()
                except OSError:
                    pass
                self.emit("connect", {"ip": ip, "port": addr[1], "banned": True})
                continue
            cid = uuid.uuid4().hex[:10]
            peer = Peer(cid=cid, conn=conn, addr=addr)
            with self.lock:
                self.clients[cid] = peer
            threading.Thread(target=self._peer_writer, args=(peer,), daemon=True).start()
            threading.Thread(target=self._peer_reader, args=(peer,), daemon=True).start()
            self.emit("connect", {"ip": ip, "port": addr[1], "banned": False})

    def _peer_writer(self, peer: Peer) -> None:
        while True:
            obj = peer.out.get()
            if obj is None:
                break
            try:
                peer.conn.sendall(encode_frame(obj))
            except OSError:
                break
        try:
            peer.conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            peer.conn.close()
        except OSError:
            pass

    def _peer_reader(self, peer: Peer) -> None:
        self._send(peer, {"type": "welcome"})
        try:
            f = peer.conn.makefile("rb")
            for line in f:
                if not line.strip():
                    continue
                try:
                    msg = json.loads(line.decode("utf-8"))
                except Exception:
                    continue
                if isinstance(msg, dict):
                    self._dispatch(peer, msg)
        except Exception:
            pass
        finally:
            self._drop(peer)

    def _drop(self, peer: Peer) -> None:
        with self.lock:
            if self.clients.pop(peer.cid, None) is None:
                return
        peer.alive = False
        peer.out.put(None)
        try:
            peer.conn.close()
        except OSError:
            pass
        if peer.nickname:
            self.emit("leave", {"nickname": peer.nickname, "ip": peer.addr[0]})
            self._broadcast({"type": "participants", "participants": self.participants()})
            self._broadcast_system(f"{peer.nickname} è uscito dalla chat.")
        self.emit("disconnect", {"nickname": peer.nickname, "ip": peer.addr[0], "port": peer.addr[1]})

    def _broadcast_system(self, text: str) -> None:
        self._broadcast({"type": "system", "text": text})

    def _valid_nick(self, nick: str, peer: Peer) -> str | None:
        nick = nick.strip()
        if not nick:
            return "Il nickname non può essere vuoto."
        if len(nick) > 24:
            return "Il nickname è troppo lungo (max 24 caratteri)."
        if any(ord(c) < 32 for c in nick):
            return "Il nickname contiene caratteri non validi."
        lower = nick.lower()
        with self.lock:
            for p in self.clients.values():
                if p.cid != peer.cid and p.nickname.lower() == lower:
                    return "Nickname già in uso."
        return None

    def _dispatch(self, peer: Peer, msg: dict) -> None:
        kind = msg.get("type")
        ip = peer.addr[0]

        if kind == "nick":
            if peer.nickname:
                self._send(peer, {"type": "notice", "text": "Nickname già impostato."})
                return
            with self.lock:
                banned = ip in self.banned_ips
            if banned:
                self._send(peer, {"type": "banned"})
                peer.out.put(None)
                peer.alive = False
                return
            wanted = str(msg.get("nickname", ""))
            err = self._valid_nick(wanted, peer)
            if err:
                self._send(peer, {"type": "notice", "text": err + " Scegli un altro nickname."})
                self._send(peer, {"type": "welcome"})
                return
            peer.nickname = wanted.strip()
            self._send(peer, {
                "type": "welcome_ok",
                "cid": peer.cid,
                "nickname": peer.nickname,
                "participants": self.participants(),
                "files": self.files_snapshot(),
                "history": self.history[-100:],
            })
            self._broadcast({"type": "participants", "participants": self.participants()})
            self._broadcast_system(f"{peer.nickname} è entrato nella chat.")
            self.emit("join", {"nickname": peer.nickname, "ip": ip, "port": peer.addr[1]})
            return

        if kind == "bye":
            try:
                peer.conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            return

        if not peer.nickname:
            return

        if kind == "chat":
            text = str(msg.get("text", "")).strip()
            if not text:
                return
            text = text[:4000]
            if text.startswith("/ban"):
                self._cmd_ban(peer, text)
                return
            if text.startswith("/nickname-modify") or text.startswith("/nick "):
                self._cmd_nick(peer, text)
                return
            item = {
                "type": "chat",
                "ip": ip,
                "nickname": peer.nickname,
                "text": text,
                "ts": time.time(),
            }
            with self.lock:
                self.history.append(item)
                self.history = self.history[-300:]
            self._broadcast(item)
            self.emit("chat", item)
            return

        if kind == "file_begin":
            rel = sanitize_relpath(msg.get("path", ""))
            if not rel:
                return
            fid = str(msg.get("file_id", ""))[:40]
            if not fid:
                return
            try:
                size = max(0, int(msg.get("size", 0)))
            except Exception:
                size = 0
            try:
                batch_count = max(1, int(msg.get("batch_count", 1)))
            except Exception:
                batch_count = 1
            batch_id = str(msg.get("batch_id") or "")[:40]
            batch_label = str(msg.get("batch_label") or rel.split("/")[0])[:160]
            batch_all_images = bool(msg.get("batch_all_images"))
            meta = {
                "type": "file_begin",
                "file_id": fid,
                "path": rel,
                "size": size,
                "origin": peer.cid,
                "sender_nick": peer.nickname,
                "sender_ip": ip,
                "ts": time.time(),
                "batch_id": batch_id,
                "batch_label": batch_label,
                "batch_count": batch_count,
                "batch_all_images": batch_all_images,
            }
            with self.lock:
                self.files.append(file_summary(meta))
                self.active[fid] = {
                    "path": rel, "label": batch_label if batch_count > 1 else rel,
                    "size": size, "done": 0, "last": 0.0,
                }
            self._broadcast(meta)
            self.emit("file_begin", meta)
            return

        if kind == "file_chunk":
            fid = str(msg.get("file_id", ""))
            with self.lock:
                act = self.active.get(fid)
            if act is None:
                return
            data = msg.get("data", "")
            self._broadcast({"type": "file_chunk", "file_id": fid, "data": data}, exclude=peer.cid)
            if isinstance(data, str):
                act["done"] += (len(data) * 3) // 4
                now = time.monotonic()
                if now - act["last"] >= 0.05 or act["done"] >= act["size"]:
                    act["last"] = now
                    self.emit("file_progress", {"file_id": fid, "path": act.get("label", act["path"]), "done": act["done"], "total": act["size"]})
            return

        if kind == "file_end":
            fid = str(msg.get("file_id", ""))
            with self.lock:
                act = self.active.pop(fid, None)
            if act is None:
                return
            self._broadcast({"type": "file_end", "file_id": fid})
            self.emit("file_end", {"file_id": fid, "path": act["path"], "label": act.get("label", act["path"]), "size": act["size"]})
            return

    def _cmd_nick(self, peer: Peer, text: str) -> None:
        parts = text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            self._send(peer, {"type": "notice", "text": "Uso: /nick <nuovo_nickname>"})
            return
        new = parts[1].strip()
        err = self._valid_nick(new, peer)
        if err:
            self._send(peer, {"type": "notice", "text": err})
            return
        old = peer.nickname
        peer.nickname = new
        self._broadcast({
            "type": "nick_change", "old": old, "new": new,
            "ip": peer.addr[0], "origin": peer.cid,
        })
        self._broadcast({"type": "participants", "participants": self.participants()})
        self.emit("nick", {"old": old, "new": new, "ip": peer.addr[0]})

    def _cmd_ban(self, peer: Peer, text: str) -> None:
        parts = text.split()
        if len(parts) != 3 or parts[2] != self.admin_code:
            self._send(peer, {"type": "notice", "text": "Codice amministratore errato o formato non valido. Uso: /ban <ip> <codice>"})
            return
        target = parts[1].strip("[]")
        if not re.match(r"^[0-9A-Fa-f:.]+$", target):
            self._send(peer, {"type": "notice", "text": "IP non valido."})
            return
        if target in self.banned_ips:
            self._send(peer, {"type": "notice", "text": f"{target} è già stato bannato."})
            return
        self.ban(target)
        self._send(peer, {"type": "notice", "text": f"{target} è stato bannato."})

    def ban(self, ip: str) -> None:
        with self.lock:
            self.banned_ips.add(ip)
            targets = [p for p in self.clients.values() if p.addr[0] == ip]
        for p in targets:
            if p.alive:
                p.out.put({"type": "banned"})
                p.alive = False
                p.out.put(None)
        self._broadcast_system(f"Il client con IP {ip} è stato bannato.")
        self.emit("ban", {"ip": ip})

    def say(self, text: str) -> None:
        item = {
            "type": "chat",
            "ip": "server",
            "nickname": "SERVER",
            "text": text,
            "ts": time.time(),
        }
        with self.lock:
            self.history.append(item)
            self.history = self.history[-300:]
        self._broadcast(item)
        self.emit("chat", item)


# ---------------------------------------------------------------------------
# Client di rete
# ---------------------------------------------------------------------------

def collect_files(p: Path) -> list[tuple[str, Path, int]]:
    """Restituisce (percorso_relativo, path_assoluto, dimensione)."""
    if p.is_file():
        return [(p.name, p, p.stat().st_size)]
    if p.is_dir():
        out: list[tuple[str, Path, int]] = []
        base = p.name
        for child in sorted(p.rglob("*")):
            if child.is_file():
                rel = f"{base}/{child.relative_to(p).as_posix()}"
                try:
                    out.append((rel, child, child.stat().st_size))
                except OSError:
                    pass
        return out
    return []


class ChatClient:
    def __init__(self, host: str, port: int, folder: Path):
        self.host = host
        self.port = port
        self.folder = folder
        self.downloads = folder / "downloads"
        self.sock: socket.socket | None = None
        self.send_lock = threading.Lock()
        self.cid: str | None = None
        self.incoming: dict[str, dict] = {}

    def connect(self, timeout: float = 8.0) -> None:
        self.sock = socket.create_connection((self.host, self.port), timeout=timeout)
        self.sock.settimeout(None)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def disconnect(self) -> None:
        try:
            if self.sock:
                self.send({"type": "bye"})
        except Exception:
            pass
        try:
            if self.sock:
                self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            if self.sock:
                self.sock.close()
        except OSError:
            pass
        self.sock = None

    def send(self, obj: dict) -> None:
        if self.sock is None:
            raise OSError("Non connesso")
        data = encode_frame(obj)
        with self.send_lock:
            self.sock.sendall(data)

    def reader_loop(self, on_event: Callable) -> None:
        """Legge i frame dal server e gestisce i file in arrivo."""
        assert self.sock is not None
        try:
            f = self.sock.makefile("rb")
            for line in f:
                if not line.strip():
                    continue
                try:
                    msg = json.loads(line.decode("utf-8"))
                except Exception:
                    continue
                if not isinstance(msg, dict):
                    continue
                self._handle_incoming(msg, on_event)
        except Exception as e:
            on_event("conn_lost", str(e))
            return
        on_event("conn_lost", "connessione chiusa dal server")

    def _handle_incoming(self, msg: dict, on_event: Callable) -> None:
        kind = msg.get("type")
        if kind == "file_begin":
            if msg.get("origin") != self.cid:
                self._begin_receive(msg)
            on_event("file_begin", msg)
        elif kind == "file_chunk":
            self._write_chunk(msg, on_event)
        elif kind == "file_end":
            done = self._end_receive(msg)
            if done:
                on_event("file_saved", done)
            on_event("file_end", msg)
        elif kind == "welcome_ok":
            self.cid = msg.get("cid")
            on_event("welcome_ok", msg)
        elif kind in ("welcome", "need_nick"):
            on_event("need_nick", None)
        else:
            on_event(kind or "unknown", msg)

    def _begin_receive(self, msg: dict) -> None:
        fid = str(msg.get("file_id", ""))
        rel = sanitize_relpath(msg.get("path", ""))
        if not fid or not rel:
            return
        nick = safe_dirname(msg.get("sender_nick") or msg.get("sender_ip") or "anonimo")
        dest = unique_path(self.downloads / nick / rel)
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.name + ".part")
            fh = open(tmp, "wb")
        except OSError:
            return
        self.incoming[fid] = {
            "path": dest, "tmp": tmp, "file": fh,
            "size": int(msg.get("size") or 0), "done": 0, "last": 0.0,
            "rel": rel, "nick": nick,
            "label": str(msg.get("batch_label") or rel),
        }

    def _write_chunk(self, msg: dict, on_event: Callable) -> None:
        fid = str(msg.get("file_id", ""))
        inc = self.incoming.get(fid)
        if inc is None:
            return
        try:
            data = base64.b64decode(msg.get("data", ""))
            inc["file"].write(data)
            inc["done"] += len(data)
        except Exception:
            return
        now = time.monotonic()
        if now - inc["last"] >= 0.05 or inc["done"] >= inc["size"]:
            inc["last"] = now
            on_event("progress", {
                "file_id": fid, "label": inc["label"],
                "done": inc["done"], "total": inc["size"],
            })

    def _end_receive(self, msg: dict) -> dict | None:
        fid = str(msg.get("file_id", ""))
        inc = self.incoming.pop(fid, None)
        if inc is None:
            return None
        try:
            inc["file"].close()
            os.replace(inc["tmp"], inc["path"])
        except OSError:
            return None
        return {
            "file_id": fid, "path": str(inc["path"]),
            "rel": inc["rel"], "size": inc["done"],
            "sender_nick": inc["nick"], "label": inc["label"],
        }

    def send_files(self, raw_path: str, on_event: Callable) -> None:
        """Invia un file o una cartella (ricorsiva). Va eseguita in un thread."""
        p = Path(raw_path.strip().strip('"').strip("'")).expanduser()
        if not p.is_absolute():
            p = Path.cwd() / p
        try:
            p = p.resolve()
        except Exception:
            pass
        if not p.exists():
            on_event("upload_error", f"Percorso non trovato: {p}")
            return
        items = collect_files(p)
        if not items:
            on_event("upload_error", f"Nessun file da inviare in: {p}")
            return
        total = sum(sz for _, _, sz in items)
        sent = 0
        last = 0.0
        batch_id = uuid.uuid4().hex[:12]
        batch_label = p.name
        batch_count = len(items)
        batch_all_images = all(is_image_name(rel) for rel, _, _ in items)
        for index, (rel, fp, size) in enumerate(items):
            fid = uuid.uuid4().hex[:12]
            on_event("local_file", {"file_id": fid, "path": str(fp), "rel": rel})
            try:
                self.send({
                    "type": "file_begin", "file_id": fid, "path": rel, "size": size,
                    "batch_id": batch_id, "batch_label": batch_label,
                    "batch_count": batch_count, "batch_index": index,
                    "batch_all_images": batch_all_images,
                })
                with open(fp, "rb") as fh:
                    while True:
                        chunk = fh.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        self.send({
                            "type": "file_chunk", "file_id": fid,
                            "data": base64.b64encode(chunk).decode("ascii"),
                        })
                        sent += len(chunk)
                        now = time.monotonic()
                        if now - last >= 0.05:
                            last = now
                            on_event("progress", {"file_id": fid, "label": batch_label, "done": sent, "total": total})
                self.send({"type": "file_end", "file_id": fid})
                on_event("progress", {"file_id": fid, "label": batch_label, "done": sent, "total": total})
            except OSError as e:
                on_event("upload_error", f"Errore durante l'invio di {fp.name}: {e}")
                return
        on_event("progress_done", {"label": batch_label})


# ---------------------------------------------------------------------------
# Widget Textual
# ---------------------------------------------------------------------------

class ChatLog(VerticalScroll, can_focus=True):
    BINDINGS = [
        Binding("up", "select_prev", "Su", show=False),
        Binding("down", "select_next", "Giù", show=False),
        Binding("enter", "open_selected", "Apri", show=False),
        Binding("pageup", "page_up", "Pagina su", show=False),
        Binding("pagedown", "page_down", "Pagina giù", show=False),
    ]

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.entries: list[dict[str, Any]] = []
        self.selected: int | None = None
        self._pending: list[Static] = []
        self._ready = False

    def on_mount(self) -> None:
        self._ready = True
        pending, self._pending = self._pending, []
        if pending:
            self.mount_all(pending)
        self.call_after_refresh(self.scroll_end, animate=False)

    def on_unmount(self) -> None:
        self._ready = False

    def add_entry(self, text: Text | str, *, css_class: str = "msg",
                  image_path: Path | None = None, file_id: str | None = None) -> dict[str, Any]:
        widget = Static(text, classes=f"msg {css_class}")
        entry = {
            "widget": widget, "text": text, "image_path": image_path,
            "file_id": file_id, "hint": False,
            "last_widget": widget, "image_widgets": [],
        }
        self.entries.append(entry)
        if self._ready:
            try:
                self.mount(widget)
                self.call_after_refresh(self.scroll_end, animate=False)
            except Exception:
                pass
        else:
            self._pending.append(widget)
        return entry

    def sixel_ready(self) -> bool:
        return SixelImage is not None and bool(getattr(self.app, "sixel_supported", False))

    def add_image_to_entry(self, entry: dict[str, Any], path: Path) -> None:
        """Aggiunge sotto la voce della chat un widget immagine inline (Sixel), se supportato."""
        if not self.sixel_ready():
            return
        try:
            widget = SixelImage(str(path), classes="chat-image")
        except Exception:
            return
        entry.setdefault("image_widgets", []).append(widget)
        if self._ready:
            try:
                self.mount(widget, after=entry.get("last_widget") or entry["widget"])
            except Exception:
                return
        else:
            self._pending.append(widget)
        entry["last_widget"] = widget
        if self._ready:
            self.call_after_refresh(self.scroll_end, animate=False)

    def set_image_path(self, file_id: str, path: Path) -> None:
        for i, entry in enumerate(self.entries):
            if entry.get("file_id") == file_id:
                entry["image_path"] = path
                if not is_image_name(str(path)):
                    return
                if self.sixel_ready():
                    if not entry.get("image_widgets"):
                        self.add_image_to_entry(entry, Path(path))
                    return
                if not entry["hint"]:
                    entry["hint"] = True
                    base = entry["text"]
                    new_text = base.copy() if isinstance(base, Text) else Text(str(base))
                    new_text.append("   [Invio: apri immagine]", style=f"bold {ACCENT}")
                    entry["text"] = new_text
                    entry["widget"].update(new_text)
                    if self.selected == i:
                        entry["widget"].add_class("selected")
                return

    def _select(self, idx: int) -> None:
        if not self.entries:
            return
        idx = max(0, min(idx, len(self.entries) - 1))
        if self.selected is not None and self.selected < len(self.entries):
            self.entries[self.selected]["widget"].remove_class("selected")
        self.selected = idx
        widget = self.entries[idx]["widget"]
        widget.add_class("selected")
        self.scroll_to_widget(widget, animate=False)

    def on_focus(self) -> None:
        if self.entries and self.selected is None:
            self._select(len(self.entries) - 1)

    def action_select_prev(self) -> None:
        self._select(len(self.entries) - 1 if self.selected is None else self.selected - 1)

    def action_select_next(self) -> None:
        self._select(0 if self.selected is None else self.selected + 1)

    def action_open_selected(self) -> None:
        if self.selected is None or self.selected >= len(self.entries):
            self.app.add_system("Nessun messaggio selezionato.")
            return
        path = self.entries[self.selected].get("image_path")
        if path and (not self.app.sixel_supported or SixelImage is None):
            self.app.open_image_file(Path(path))


class ChatInput(Input):
    """Input con cronologia (frecce Su/Giù)."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.history: list[str] = []
        self.hpos: int | None = None

    def remember(self, text: str) -> None:
        if text and (not self.history or self.history[-1] != text):
            self.history.append(text)
        self.hpos = None

    def on_key(self, event: events.Key) -> None:
        if event.key == "up":
            if self.history:
                if self.hpos is None:
                    self.hpos = len(self.history)
                if self.hpos > 0:
                    self.hpos -= 1
                self.value = self.history[self.hpos]
                self.cursor_position = len(self.value)
            event.stop()
            event.prevent_default()
        elif event.key == "down":
            if self.hpos is not None:
                self.hpos += 1
                if self.hpos >= len(self.history):
                    self.hpos = None
                    self.value = ""
                else:
                    self.value = self.history[self.hpos]
                self.cursor_position = len(self.value)
            event.stop()
            event.prevent_default()


class NicknameScreen(ModalScreen[str | None]):
    CSS = """
    NicknameScreen { align: center middle; background: #000000 85%; }
    #nickbox { width: 50; height: auto; border: double #ffffff; background: #000000; padding: 1 2; }
    #nicklabel { color: #ffffff; margin-bottom: 1; }
    #nickinput { border: double #00d7d7; background: #000000; color: #ffffff; }
    #nickinput:focus { border: double #00d7d7; }
    """

    def compose(self) -> ComposeResult:
        with Vertical(id="nickbox"):
            yield Static("Inserisci il tuo nickname (Invio per confermare, Esc per uscire)", id="nicklabel")
            yield Input(id="nickinput", placeholder="nickname")

    def on_mount(self) -> None:
        self.query_one("#nickinput", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        value = event.value.strip()
        if value:
            self.dismiss(value)
        else:
            self.query_one("#nickinput", Input).value = ""

    def on_key(self, event: events.Key) -> None:
        if event.key == "escape":
            self.dismiss(None)


# ---------------------------------------------------------------------------
# App Textual condivisa
# ---------------------------------------------------------------------------

BASE_CSS = """
Screen { background: #000000; color: #ffffff; }

Horizontal#main { height: 1fr; }

Vertical#side {
    width: 34; height: 1fr;
    margin: 0 1 0 0;
    border: double #ffffff;
    border-title-color: #00d7d7;
    background: #000000;
    padding: 0 1;
}
Vertical#center {
    width: 1fr; height: 1fr;
    border: double #ffffff;
    border-title-color: #00d7d7;
    background: #000000;
}
VerticalScroll#side_scroll { height: 1fr; scrollbar-size-vertical: 1; }
#side_body { color: #ffffff; height: auto; }

ChatLog#log {
    height: 1fr;
    padding: 0 1;
    scrollbar-size-vertical: 1;
    background: #000000;
    border: none;
}
ChatLog#log:focus { background: #000000; }
.msg { height: auto; width: 1fr; color: #ffffff; }
.msg.system { color: #8a8a8a; }
.msg.selected { background: #004f4f; }
.chat-image {
    width: 36; height: auto;
    max-height: 16;
    margin: 0 0 1 2;
    background: #000000;
}

#progress { height: 1; width: 1fr; background: #000000; padding: 0 1; }

ChatInput#input {
    height: 3;
    border: double #ffffff;
    border-title-color: #00d7d7;
    background: #000000;
    color: #ffffff;
    padding: 0 1;
}
ChatInput#input:focus { border: double #00d7d7; }
ChatInput#input > .input--cursor { background: #00d7d7; color: #000000; }
ChatInput#input > .input--selection { background: #005f5f; color: #ffffff; }
ChatInput#input > .input--placeholder { color: #6a6a6a; }

Footer { background: #000000; color: #ffffff; }
Footer > .footer--key { background: #000000; color: #00d7d7; }
Footer > .footer--description { background: #000000; color: #ffffff; }
"""


class BaseChatApp(App):
    CSS = BASE_CSS
    BINDINGS = [
        Binding("tab", "cycle_focus", "Pannello", show=False, priority=True),
        Binding("f1", "show_help", "Help", show=True),
        Binding("f2", "show_list", "Partecipanti", show=True),
        Binding("f3", "show_tree", "FileTree", show=True),
        Binding("ctrl+q", "quit_chat", "Esci", show=True),
    ]

    def __init__(self, folder: Path, sixel_supported: bool, max_width: int = 800, **kwargs) -> None:
        super().__init__(**kwargs)
        self.folder = folder
        self.sixel_supported = sixel_supported
        self.max_width = max_width
        self.participants: list[dict] = []
        self.files: list[dict] = []
        self.side_mode = "list"
        self._loop: asyncio.AbstractEventLoop | None = None
        self._events: asyncio.Queue | None = None
        self._progress_timer = None

    # ---- UI di base ----
    def compose(self) -> ComposeResult:
        with Horizontal(id="main"):
            with Vertical(id="side"):
                with VerticalScroll(id="side_scroll"):
                    yield Static("", id="side_body")
            with Vertical(id="center"):
                yield ChatLog(id="log")
                yield Static("", id="progress")
                yield ChatInput(id="input")
        yield Footer()

    def on_mount(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._events = asyncio.Queue()
        self.query_one("#side").border_title = "Partecipanti"
        self.query_one("#center").border_title = "Chat"
        self.query_one("#input").border_title = "Messaggio"
        self.query_one("#input", ChatInput).focus()
        self._pump_task = asyncio.create_task(self._pump())
        self.setup_network()

    def on_unmount(self) -> None:
        self.cleanup()

    def setup_network(self) -> None:
        pass

    def cleanup(self) -> None:
        pass

    def push_event(self, kind: str, payload: Any = None) -> None:
        loop, events = self._loop, self._events
        if loop is None or events is None:
            return
        try:
            loop.call_soon_threadsafe(events.put_nowait, (kind, payload))
        except RuntimeError:
            pass

    async def _pump(self) -> None:
        assert self._events is not None
        while True:
            kind, payload = await self._events.get()
            try:
                self.handle_event(kind, payload)
            except Exception as e:  # la UI non deve mai bloccarsi
                try:
                    self.add_system(f"Errore interno: {e}")
                except Exception:
                    pass

    def handle_event(self, kind: str, payload: Any) -> None:
        pass

    # ---- helpers ----
    def log_widget(self) -> ChatLog:
        return self.query_one("#log", ChatLog)

    def add_system(self, text: str) -> None:
        self.log_widget().add_entry(Text(text, style=DIM), css_class="system")

    def add_chat(self, item: dict) -> None:
        ip = str(item.get("ip", "?"))
        nickname = str(item.get("nickname", "?"))
        t = Text()
        t.append(f"[{ip}] ", style=DIM)
        t.append(nickname, style=f"bold {nick_color(nickname, ip)}")
        t.append(": ", style="#ffffff")
        t.append(str(item.get("text", "")), style="#ffffff")
        self.log_widget().add_entry(t)

    def get_participants(self) -> list[dict]:
        return self.participants

    def update_side(self) -> None:
        body = self.query_one("#side_body", Static)
        side = self.query_one("#side")
        if self.side_mode == "tree":
            side.border_title = "FileTree"
            paths = [f.get("path", "") for f in self.files if isinstance(f, dict) and f.get("path")]
            if not paths:
                body.update(Text("Nessun file inviato", style=DIM))
                return
            lines = render_tree(paths)
            t = Text()
            t.append("files/\n", style=f"bold {ACCENT}")
            for i, line in enumerate(lines):
                t.append(line, style="#ffffff")
                if i < len(lines) - 1:
                    t.append("\n")
            body.update(t)
        else:
            side.border_title = "Partecipanti"
            people = [p for p in self.get_participants() if isinstance(p, dict)]
            if not people:
                body.update(Text("Nessun partecipante", style=DIM))
                return
            t = Text()
            for i, p in enumerate(people):
                if i:
                    t.append("\n")
                nick = str(p.get("nickname", "?"))
                ip = str(p.get("ip", "?"))
                col = nick_color(nick, ip)
                t.append("● ", style=col)
                t.append(nick, style=f"bold {col}")
                t.append("\n")
                t.append(f"  IP {ip}", style=DIM)
                if p.get("port"):
                    t.append(f"  porta {p['port']}", style=DIM)
            body.update(t)

    def add_file_entry(self, meta: dict, *, own: bool) -> None:
        path = meta.get("path", "?")
        size = format_size(int(meta.get("size") or 0))
        icon = "🖼" if is_image_name(path) else "📎"
        t = Text()
        if own:
            t.append("📤 ", style="#ffffff")
            t.append("Hai inviato ", style="#ffffff")
            t.append(path, style=f"bold {ACCENT}")
            t.append(f" ({size})", style=DIM)
        else:
            sender = str(meta.get("sender_nick", "?"))
            col = nick_color(sender, str(meta.get("sender_ip", "")))
            t.append(f"{icon} ", style="#ffffff")
            t.append(sender, style=f"bold {col}")
            t.append(f" ha inviato {path} ({size})", style="#ffffff")
        self.log_widget().add_entry(t, css_class="file", file_id=meta.get("file_id"))

    # ---- barra di avanzamento ----
    def _cancel_progress_timer(self) -> None:
        if self._progress_timer is not None:
            try:
                self._progress_timer.stop()
            except Exception:
                pass
            self._progress_timer = None

    def set_progress(self, label: str, done: int, total: int) -> None:
        self._cancel_progress_timer()
        bar, pct = progress_bar(done, total)
        t = Text()
        t.append(" ")
        t.append(f"{label} ", style="#ffffff")
        t.append(bar, style=ACCENT)
        t.append(f" {pct}%", style="#ffffff")
        self.query_one("#progress", Static).update(t)

    def finish_progress(self, label: str) -> None:
        self.set_progress(label, 1, 1)
        self._progress_timer = self.set_timer(1.5, self.clear_progress)

    def clear_progress(self) -> None:
        self._progress_timer = None
        try:
            self.query_one("#progress", Static).update("")
        except Exception:
            pass

    # ---- Sixel ----
    def open_image_file(self, path: Path) -> None:
        if not path.exists():
            self.add_system(f"Immagine non disponibile: {path.name}")
            return
        if not self.sixel_supported:
            self.add_system(
                f"Sixel non supportato: mostro solo il nome. '{path.name}' è salvata in {path.parent}"
            )
            return
        data = encode_sixel(path, self.folder, self.max_width)
        if not data:
            self.add_system(
                f"Conversione Sixel non riuscita per {path.name}. Controlla img_inshell (img2bin.exe, bin2sixel.exe)."
            )
            return
        with self.suspend():
            out = sys.stdout.buffer
            header = (
                f" {path.name}   ({path.parent})\r\n"
                " Premi un tasto per tornare alla chat...\r\n\r\n"
            )
            out.write(b"\x1b[2J\x1b[H")
            out.write(header.encode("utf-8", "replace"))
            out.flush()
            out.write(data)
            out.write(b"\r\n")
            out.flush()
            wait_for_key()
        self.refresh()

    # ---- azioni tastiera ----
    def action_cycle_focus(self) -> None:
        inp = self.query_one("#input", ChatInput)
        log = self.log_widget()
        if inp.has_focus:
            log.focus()
        else:
            inp.focus()

    def action_show_list(self) -> None:
        self.side_mode = "list"
        self.update_side()

    def action_show_tree(self) -> None:
        self.side_mode = "tree"
        self.update_side()

    def action_show_help(self) -> None:
        self.show_help()

    def show_help(self) -> None:
        pass

    def action_quit_chat(self) -> None:
        self.cleanup()
        self.exit()

    # ---- input ----
    def handle_command(self, text: str) -> bool:
        """Comandi comuni (senza distinzione maiuscole/minuscole). Restituisce True se gestito."""
        low = text.strip().lower()
        if low == "/list":
            self.action_show_list()
            return True
        if low == "/filetree":
            self.action_show_tree()
            return True
        if low == "/help":
            self.show_help()
            return True
        return False

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        inp = self.query_one("#input", ChatInput)
        text = event.value.strip()
        if not text or inp.disabled:
            return
        if self.handle_command(text):
            inp.value = ""
            return
        inp.remember(text)
        self.submit_command(text)
        inp.value = ""
        inp.focus()

    def submit_command(self, text: str) -> None:
        pass


# ---------------------------------------------------------------------------
# App client
# ---------------------------------------------------------------------------

class ClientChatApp(BaseChatApp):
    def __init__(self, client: ChatClient, host: str, port: int,
                 sixel_supported: bool, max_width: int = 800) -> None:
        super().__init__(client.folder, sixel_supported, max_width)
        self.client = client
        self.host = host
        self.port = port
        self.nickname = ""
        self.local_paths: dict[str, Path] = {}
        self.pending_local: dict[str, Path] = {}
        self.files_by_id: dict[str, dict] = {}
        self.batches: dict[str, dict] = {}
        self.batch_by_file: dict[str, str] = {}

    def setup_network(self) -> None:
        self.query_one("#input").border_title = "Messaggio"
        self.query_one("#input", ChatInput).placeholder = "/send_files <file o cartella>  |  /list  |  /fileTree"
        threading.Thread(target=self.client.reader_loop, args=(self.push_event,), daemon=True).start()

    def cleanup(self) -> None:
        if getattr(self, "_cleaned", False):
            return
        self._cleaned = True
        try:
            self.client.disconnect()
        except Exception:
            pass

    def show_help(self) -> None:
        for line in (
            "Comandi: /send_files <file o cartella>  |  /list  |  /fileTree  |  /nick <nome>  |  /ban <ip> <codice>  |  /help  |  exit",
            "Tasti: Tab cambia pannello (messaggio / chat), Su-Giù scorri e selezioni, Invio invia il messaggio, F2 partecipanti, F3 albero file, Ctrl+Q esce.",
            "Sixel: " + ("supportato — le immagini appaiono da sole nella chat." if self.sixel_supported else "non supportato — le immagini vengono salvate e mostrate come nome file."),
        ):
            self.add_system(line)

    def submit_command(self, text: str) -> None:
        if text.lower() in ("exit", "/quit"):
            self.action_quit_chat()
            return
        arg = parse_send_files(text)
        if arg is not None:
            if not arg:
                self.add_system("Uso: /send_files <percorso file o cartella>")
                return
            threading.Thread(
                target=self.client.send_files,
                args=(arg, self.push_event),
                daemon=True,
            ).start()
            return
        try:
            self.client.send({"type": "chat", "text": text})
        except OSError as e:
            self.add_system(f"Invio non riuscito: {e}")

    def handle_event(self, kind: str, payload: Any) -> None:
        if kind == "need_nick":
            self.ask_nickname()
        elif kind == "welcome_ok":
            self.on_welcome(payload)
        elif kind == "chat":
            self.add_chat(payload)
        elif kind in ("system", "notice"):
            self.add_system(payload.get("text", ""))
        elif kind == "participants":
            self.participants = list(payload.get("participants") or []) if isinstance(payload, dict) else []
            self.update_side()
        elif kind == "file_begin":
            self.on_file_begin(payload)
        elif kind == "local_file":
            fid = payload["file_id"]
            path = Path(payload["path"])
            self.local_paths[fid] = path
            self.pending_local[fid] = path
        elif kind == "progress":
            self.set_progress(payload.get("label", ""), int(payload.get("done", 0)), int(payload.get("total", 0)))
        elif kind == "progress_done":
            self.finish_progress(payload.get("label", "Completato"))
        elif kind == "file_saved":
            self.on_file_saved(payload)
        elif kind == "file_end":
            self.on_file_end(payload)
        elif kind == "nick_change":
            self.add_system(f"{payload.get('old')} ora si chiama {payload.get('new')} ({payload.get('ip')})")
            if payload.get("origin") == self.client.cid:
                self.nickname = payload.get("new", self.nickname)
        elif kind == "banned":
            self.add_system("Sei stato bannato dal server. Non puoi più inviare messaggi.")
            self.disable_input()
        elif kind == "conn_lost":
            self.add_system(f"Connessione terminata: {payload}")
            self.disable_input()
        elif kind == "upload_error":
            self.clear_progress()
            self.add_system(str(payload))

    def disable_input(self) -> None:
        try:
            inp = self.query_one("#input", ChatInput)
            inp.disabled = True
            inp.placeholder = "Connessione non attiva"
        except Exception:
            pass
        self.clear_progress()

    def ask_nickname(self) -> None:
        def done(value: str | None) -> None:
            if not value:
                self.action_quit_chat()
                return
            try:
                self.client.send({"type": "nick", "nickname": value})
            except OSError as e:
                self.add_system(f"Inserimento nickname non riuscito: {e}")
                self.disable_input()

        self.push_screen(NicknameScreen(), done)

    def on_welcome(self, obj: dict) -> None:
        self.client.cid = obj.get("cid")
        self.nickname = obj.get("nickname", "")
        self.participants = list(obj.get("participants") or [])
        self.files = list(obj.get("files") or [])
        self.files_by_id = {f["file_id"]: f for f in self.files if f.get("file_id")}
        self.add_system(f"Connesso come {self.nickname} a {self.host}:{self.port}")
        for item in obj.get("history") or []:
            self.add_chat(item)
        self.update_side()
        self.query_one("#input", ChatInput).focus()

    def _register_file(self, meta: dict) -> None:
        fid = meta.get("file_id", "")
        self.files_by_id[fid] = meta
        if fid and not any(f.get("file_id") == fid for f in self.files):
            self.files.append(file_summary(meta))

    def on_file_begin(self, meta: dict) -> None:
        fid = meta.get("file_id", "")
        own = meta.get("origin") == self.client.cid
        self._register_file(meta)
        try:
            count = int(meta.get("batch_count") or 1)
        except Exception:
            count = 1
        if count > 1:
            # cartella: nessun messaggio per file, si mostra solo al termine
            bid = str(meta.get("batch_id") or "batch")
            b = self.batches.get(bid)
            if b is None:
                b = {
                    "label": str(meta.get("batch_label") or meta.get("path", "cartella")),
                    "total": count,
                    "all_images": bool(meta.get("batch_all_images")),
                    "own": own,
                    "sender": meta.get("sender_nick") or meta.get("sender_ip") or "?",
                    "files": {}, "order": [], "done": 0,
                }
                self.batches[bid] = b
            if fid not in b["files"]:
                b["files"][fid] = {"path": None, "rel": meta.get("path", "")}
                b["order"].append(fid)
            if own:
                lp = self.local_paths.get(fid) or self.pending_local.pop(fid, None)
                if lp is not None:
                    b["files"][fid]["path"] = Path(lp)
            self.batch_by_file[fid] = bid
            return
        if self.side_mode == "tree":
            self.update_side()
        self.add_file_entry(meta, own=own)
        if own:
            path = self.local_paths.get(fid) or self.pending_local.pop(fid, None)
            if path is not None and is_image_name(str(path)):
                self.log_widget().set_image_path(fid, path)

    def on_file_saved(self, info: dict) -> None:
        fid = info.get("file_id", "")
        path = Path(info["path"])
        bid = self.batch_by_file.get(fid)
        if bid and bid in self.batches:
            b = self.batches[bid]
            if fid in b["files"]:
                b["files"][fid]["path"] = path
            return
        self.log_widget().set_image_path(fid, path)
        rel = info.get("rel", path.name)
        if is_image_name(rel) and not self.sixel_supported:
            self.add_system(f"Sixel non supportato: '{rel}' salvata in {path}")

    def on_file_end(self, meta: dict) -> None:
        fid = str(meta.get("file_id", ""))
        bid = self.batch_by_file.get(fid)
        if bid and bid in self.batches:
            b = self.batches[bid]
            entry = b["files"].get(fid)
            if entry is not None and not entry.get("ended"):
                entry["ended"] = True
                b["done"] += 1
            if b["done"] >= b["total"]:
                self._finalize_batch(bid)
            return
        info = self.files_by_id.get(fid, {})
        if info.get("origin") != self.client.cid:
            label = meta.get("label") or info.get("path") or "File"
            self.finish_progress(Path(str(label)).name)

    def _finalize_batch(self, bid: str) -> None:
        b = self.batches.pop(bid, None)
        if not b:
            return
        for fid in b["order"]:
            self.batch_by_file.pop(fid, None)
        label = b["label"]
        n = len(b["order"]) or b["total"]
        t = Text()
        if b["own"]:
            t.append("📤 ", style="#ffffff")
            t.append("Hai inviato ", style="#ffffff")
            t.append(label, style=f"bold {ACCENT}")
            t.append(f" ({n} file)", style=DIM)
        else:
            sender = str(b["sender"])
            t.append("📎 ", style="#ffffff")
            t.append(sender, style=f"bold {nick_color(sender)}")
            t.append(" ha inviato ", style="#ffffff")
            t.append(label, style=f"bold {ACCENT}")
            t.append(f" ({n} file)", style=DIM)
        entry = self.log_widget().add_entry(t, css_class="file")
        if b["all_images"] and SixelImage is not None and self.sixel_supported:
            for fid in b["order"]:
                p = b["files"].get(fid, {}).get("path")
                if p is not None:
                    self.log_widget().add_image_to_entry(entry, Path(p))
        elif b["all_images"] and not self.sixel_supported:
            self.add_system(f"Sixel non supportato: immagini della cartella salvate in {self.client.downloads}")
        if self.side_mode == "tree":
            self.update_side()
        self.finish_progress(label)


# ---------------------------------------------------------------------------
# App server
# ---------------------------------------------------------------------------

def local_ip_addresses() -> list[str]:
    ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127."):
                ips.add(ip)
    except OSError:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        if ip and not ip.startswith("127."):
            ips.add(ip)
        s.close()
    except OSError:
        pass
    return sorted(ips)


class ServerChatApp(BaseChatApp):
    def __init__(self, host: str, port: int, admin_code: str | None,
                 sixel_supported: bool, max_width: int = 800) -> None:
        super().__init__(Path(__file__).resolve().parent, sixel_supported, max_width)
        self.bind_host = host
        self.bind_port = port
        self.admin_code = admin_code
        self.server: ChatServer | None = None
        self.batches: dict[str, dict] = {}
        self.batch_by_file: dict[str, str] = {}

    def setup_network(self) -> None:
        self.server = ChatServer(self.bind_host, self.bind_port, self.push_event, self.admin_code)
        try:
            self.server.start()
        except OSError as e:
            self.add_system(f"Impossibile avviare il server su {self.bind_host}:{self.bind_port}: {e}")
            self.disable_input()
            return
        self.query_one("#input").border_title = "Console admin"
        self.query_one("#input", ChatInput).placeholder = "/ban <ip>  |  /say <messaggio>  |  /list  |  /fileTree  |  /help  |  exit"
        self.add_system(f"Server in ascolto su {self.bind_host}:{self.bind_port}")
        self.add_system(f"Admin code: {self.server.admin_code}")
        ips = local_ip_addresses()
        if ips:
            self.add_system("IP locali di questo PC: " + ", ".join(ips))
        self.add_system(f"Port forwarding: inoltra la porta TCP {self.bind_port} del router verso l'IP locale di questo PC.")
        self.update_side()

    def cleanup(self) -> None:
        if getattr(self, "_cleaned", False):
            return
        self._cleaned = True
        try:
            if self.server:
                self.server.stop()
        except Exception:
            pass

    def disable_input(self) -> None:
        try:
            inp = self.query_one("#input", ChatInput)
            inp.disabled = True
        except Exception:
            pass

    def get_participants(self) -> list[dict]:
        return self.server.participants() if self.server else []

    def show_help(self) -> None:
        for line in (
            "Console server: /ban <ip>  |  /say <messaggio>  |  /list  |  /fileTree  |  /help  |  exit",
            "Tasti: Tab cambia pannello, Su-Giù scorri la chat, F2 partecipanti, F3 albero file, Ctrl+Q esce.",
            "I client possono usare /ban <ip> <admin_code> per bannare un IP dalla rete.",
        ):
            self.add_system(line)

    def submit_command(self, text: str) -> None:
        low = text.lower()
        if low in ("exit", "/quit"):
            self.action_quit_chat()
            return
        if not self.server:
            return
        if low.startswith("/ban"):
            parts = text.split()
            if len(parts) != 2:
                self.add_system("Uso: /ban <ip>")
                return
            self.server.ban(parts[1].strip("[]"))
            return
        if low.startswith("/say "):
            msg = text[5:].strip()
            if msg:
                self.server.say(msg)
            return
        self.add_system("Comando non riconosciuto. Usa /help.")

    def handle_event(self, kind: str, payload: Any) -> None:
        if kind == "connect":
            if payload.get("banned"):
                self.add_system(f"Connessione rifiutata (IP bannato): {payload.get('ip')}")
        elif kind == "disconnect":
            self.update_side()
        elif kind == "join":
            self.update_side()
            self.add_system(f"{payload.get('nickname')} è entrato ({payload.get('ip')}:{payload.get('port')})")
        elif kind == "leave":
            self.update_side()
            self.add_system(f"{payload.get('nickname')} è uscito ({payload.get('ip')})")
        elif kind == "ban":
            self.update_side()
            self.add_system(f"IP {payload.get('ip')} bannato.")
        elif kind == "nick":
            self.update_side()
            self.add_system(f"{payload.get('old')} ora si chiama {payload.get('new')} ({payload.get('ip')})")
        elif kind == "chat":
            self.add_chat(payload)
        elif kind == "file_begin":
            fid = payload.get("file_id", "")
            if not any(f.get("file_id") == fid for f in self.files):
                self.files.append(file_summary(payload))
            if self.side_mode == "tree":
                self.update_side()
            try:
                count = int(payload.get("batch_count") or 1)
            except Exception:
                count = 1
            label = payload.get("batch_label") or payload.get("path", "")
            if count > 1:
                bid = str(payload.get("batch_id") or "batch")
                b = self.batches.get(bid)
                if b is None:
                    b = {
                        "label": label, "total": count, "done": 0, "ended": set(),
                        "sender": payload.get("sender_nick") or payload.get("sender_ip") or "?",
                    }
                    self.batches[bid] = b
                self.batch_by_file[fid] = bid
                self.set_progress(label, 0, int(payload.get("size") or 0))
            else:
                self.add_file_entry(payload, own=False)
                self.set_progress(payload.get("path", ""), 0, int(payload.get("size") or 0))
        elif kind == "file_progress":
            self.set_progress(payload.get("path", ""), int(payload.get("done", 0)), int(payload.get("total", 0)))
        elif kind == "file_end":
            fid = str(payload.get("file_id", ""))
            bid = self.batch_by_file.pop(fid, None)
            if bid and bid in self.batches:
                b = self.batches[bid]
                if fid not in b["ended"]:
                    b["ended"].add(fid)
                    b["done"] += 1
                self.set_progress(b["label"], b["done"], b["total"])
                if b["done"] >= b["total"]:
                    self.batches.pop(bid, None)
                    self.add_system(f"{b['sender']} ha inviato la cartella {b['label']} ({b['done']} file)")
                    self.finish_progress(b["label"])
                    if self.side_mode == "tree":
                        self.update_side()
            else:
                label = Path(str(payload.get("path") or "File")).name
                self.finish_progress(label)
        elif kind in ("system", "notice"):
            self.add_system(payload.get("text", ""))
        elif kind == "upload_error":
            self.add_system(str(payload))


# ---------------------------------------------------------------------------
# Modalita' senza TUI (--no-ux): console classica + barra di avanzamento
# ---------------------------------------------------------------------------

def _enable_ansi() -> bool:
    try:
        if not sys.stdout.isatty():
            return False
    except Exception:
        return False
    if os.name == "nt":
        try:
            import ctypes

            k32 = ctypes.windll.kernel32
            handle = k32.GetStdHandle(-11)
            mode = ctypes.c_uint()
            if k32.GetConsoleMode(handle, ctypes.byref(mode)):
                k32.SetConsoleMode(handle, mode.value | 0x0004)
                return True
        except Exception:
            pass
        return bool(os.environ.get("WT_SESSION") or os.environ.get("TERM"))
    return True


class PlainConsole:
    """Console di testo: colori ANSI, prompt ridisegnato e barra di avanzamento sotto i messaggi."""

    def __init__(self, prompt: str, sixel_ok: bool = False):
        self.lock = threading.RLock()
        self.prompt = prompt
        self.ansi = _enable_ansi()
        self.sixel_ok = sixel_ok
        self.bar_active = False
        self.bar_text = ""
        self.prompt_shown = False
        self._timer: threading.Timer | None = None

    def color(self, text: str, hexcolor: str, bold: bool = True) -> str:
        if not self.ansi:
            return text
        r, g, b = int(hexcolor[1:3], 16), int(hexcolor[3:5], 16), int(hexcolor[5:7], 16)
        code = ("1;" if bold else "") + f"38;2;{r};{g};{b}"
        return f"\x1b[{code}m{text}\x1b[0m"

    def gray(self, text: str) -> str:
        if not self.ansi:
            return text
        return f"\x1b[38;2;138;138;138m{text}\x1b[0m"

    def nick(self, nickname: str, ip: str = "") -> str:
        return self.color(nickname, nick_color(nickname, ip))

    def show_prompt(self) -> None:
        """Mostra il prompt prima di leggere una riga (evita prompt doppi)."""
        with self.lock:
            self.prompt_shown = True
            sys.stdout.write(self.prompt if not self.ansi else "\r\x1b[K" + self.prompt)
            sys.stdout.flush()

    def end_prompt(self) -> None:
        with self.lock:
            self.prompt_shown = False

    def _redraw_bottom(self) -> None:
        if self.bar_active and self.bar_text:
            sys.stdout.write(self.bar_text + "\n")
        if self.prompt_shown:
            sys.stdout.write(self.prompt)
        sys.stdout.flush()

    def line(self, text: str) -> None:
        """Stampa una riga senza sovrascrivere il prompt o i messaggi precedenti."""
        with self.lock:
            if not self.ansi:
                # console senza colori/ANSI (oppure stdin/stdout non interattivi)
                sys.stdout.write("\n" + text + "\n")
                sys.stdout.flush()
                return
            if self.bar_active and self.bar_text:
                # il cursore e' sulla riga sotto la barra; la barra e' la riga sopra
                sys.stdout.write("\x1b[1A\r\x1b[K")
                sys.stdout.write(text + "\n")
                sys.stdout.write("\r\x1b[K")
                self._redraw_bottom()
            else:
                sys.stdout.write("\r\x1b[K" + text + "\n")
                if self.prompt_shown:
                    sys.stdout.write(self.prompt)
                sys.stdout.flush()

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            try:
                self._timer.cancel()
            except Exception:
                pass
            self._timer = None

    def bar(self, text: str) -> None:
        with self.lock:
            self._cancel_timer()
            if not self.ansi:
                return
            if not self.bar_active:
                self.bar_active = True
                self.bar_text = text
                # crea la riga della barra appena sopra il prompt (se visibile)
                sys.stdout.write("\r\x1b[K" + text + "\n" + (self.prompt if self.prompt_shown else ""))
                sys.stdout.flush()
            else:
                self.bar_text = text
                sys.stdout.write("\x1b[s\x1b[1A\r\x1b[K" + text + "\x1b[u")
                sys.stdout.flush()

    def image(self, title: str, data: bytes) -> None:
        """Disegna un'immagine Sixel nel flusso della console (sotto i messaggi)."""
        with self.lock:
            if not self.ansi:
                sys.stdout.write("\n" + title + "\n")
                sys.stdout.flush()
            else:
                if self.bar_active and self.bar_text:
                    sys.stdout.write("\x1b[1A\r\x1b[K")
                else:
                    sys.stdout.write("\r\x1b[K")
                sys.stdout.write(title + "\n")
                sys.stdout.flush()
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.write(b"\n")
            sys.stdout.buffer.flush()
            if self.ansi:
                if self.bar_active and self.bar_text:
                    sys.stdout.write(self.bar_text + "\n")
                if self.prompt_shown:
                    sys.stdout.write(self.prompt)
                sys.stdout.flush()

    def finish_bar(self, text: str, hold: float = 1.2) -> None:
        if not self.ansi:
            return
        self.bar(text)
        with self.lock:
            self._timer = threading.Timer(hold, self._clear_bar)
            self._timer.daemon = True
            self._timer.start()

    def _clear_bar(self) -> None:
        with self.lock:
            self._timer = None
            if not self.bar_active:
                return
            self.bar_active = False
            self.bar_text = ""
            sys.stdout.write("\x1b[s\x1b[1A\r\x1b[K\x1b[u")
            sys.stdout.flush()

    def _short_label(self, label: str) -> str:
        cols = shutil.get_terminal_size((100, 30)).columns
        max_label = max(10, cols - BAR_WIDTH - 10)
        if len(label) <= max_label:
            return label
        return "…" + label[-(max_label - 1):]

    def progress(self, label: str, done: int, total: int) -> None:
        self.bar(" " + progress_bar_str(self._short_label(label), done, total))

    def finish_progress(self, label: str) -> None:
        self.finish_bar(" " + progress_bar_str(self._short_label(label), 1, 1))


def run_plain_client(client: ChatClient, host: str, port: int, max_width: int = 800) -> None:
    """Client senza TUI: messaggi a schermo, prompt 'Tu: ', barra di avanzamento e immagini Sixel."""
    try:
        sixel_ok = detect_sixel_support()
    except Exception:
        sixel_ok = False
    console = PlainConsole("Tu: ", sixel_ok=sixel_ok)

    def show_image(path: Path, name: str) -> None:
        if not console.sixel_ok or not path.exists():
            return
        data = encode_sixel(path, client.folder, max_width)
        if data:
            console.image(f"🖼 {name}", data)
    st: dict[str, Any] = {
        "nickname": "", "cid": None, "participants": [], "files": [],
        "files_by_id": {}, "local_paths": {}, "pending_local": {},
        "batches": {}, "batch_by_file": {}, "exit": False,
        "nick_ready": threading.Event(), "nick_result": threading.Event(),
        "last_notice": "",
    }

    def register(meta: dict) -> None:
        fid = meta.get("file_id", "")
        st["files_by_id"][fid] = meta
        if fid and not any(f.get("file_id") == fid for f in st["files"]):
            st["files"].append(meta)

    def add_chat_line(item: dict) -> None:
        ip = str(item.get("ip", "?"))
        nick = str(item.get("nickname", "?"))
        console.line(f"{console.gray(f'[{ip}]')} {console.nick(nick, ip)}: {item.get('text', '')}")

    def finalize_batch(bid: str) -> None:
        b = st["batches"].pop(bid, None)
        if not b:
            return
        for fid in b["order"]:
            st["batch_by_file"].pop(fid, None)
        n = len(b["order"]) or b["total"]
        label = b["label"]
        if b["own"]:
            console.line(f"📤 Hai inviato {label} ({n} file)")
        else:
            sender = str(b["sender"])
            console.line(f"📎 {console.nick(sender)} ha inviato {label} ({n} file)")
        if b["all_images"]:
            if console.sixel_ok:
                for fid in b["order"]:
                    p = b["files"].get(fid, {}).get("path")
                    if p is not None:
                        show_image(Path(p), Path(str(p)).name)
            else:
                console.line(console.gray(
                    f"Sixel non supportato: immagini della cartella salvate in {client.downloads}"
                ))
        console.finish_progress(label)

    def on_file_begin(meta: dict) -> None:
        fid = meta.get("file_id", "")
        own = meta.get("origin") == st["cid"]
        register(meta)
        try:
            count = int(meta.get("batch_count") or 1)
        except Exception:
            count = 1
        if count > 1:
            bid = str(meta.get("batch_id") or "batch")
            b = st["batches"].get(bid)
            if b is None:
                b = {
                    "label": str(meta.get("batch_label") or meta.get("path", "cartella")),
                    "total": count, "all_images": bool(meta.get("batch_all_images")),
                    "own": own, "sender": meta.get("sender_nick") or meta.get("sender_ip") or "?",
                    "files": {}, "order": [], "done": 0,
                }
                st["batches"][bid] = b
            if fid not in b["files"]:
                b["files"][fid] = {"path": None, "rel": meta.get("path", "")}
                b["order"].append(fid)
            if own:
                lp = st["local_paths"].get(fid) or st["pending_local"].pop(fid, None)
                if lp is not None:
                    b["files"][fid]["path"] = Path(lp)
            st["batch_by_file"][fid] = bid
            return
        path = meta.get("path", "?")
        size = format_size(int(meta.get("size") or 0))
        if own:
            lp = st["local_paths"].get(fid) or st["pending_local"].pop(fid, None)
            console.line(f"📤 Hai inviato {path} ({size})")
            if lp is not None and is_image_name(str(lp)):
                show_image(Path(lp), Path(str(path)).name)
        else:
            sender = str(meta.get("sender_nick") or meta.get("sender_ip") or "?")
            console.line(f"📎 {console.nick(sender, str(meta.get('sender_ip', '')))} ha inviato {path} ({size})")

    def on_file_saved(info: dict) -> None:
        fid = info.get("file_id", "")
        bid = st["batch_by_file"].get(fid)
        if bid and bid in st["batches"]:
            b = st["batches"][bid]
            if fid in b["files"]:
                b["files"][fid]["path"] = Path(info["path"])
            return
        path = Path(info["path"])
        rel = info.get("rel", path.name)
        if is_image_name(rel):
            if console.sixel_ok:
                show_image(path, Path(rel).name)
            else:
                console.line(console.gray(f"Sixel non supportato: '{rel}' salvata in {path}"))

    def on_file_end(meta: dict) -> None:
        fid = str(meta.get("file_id", ""))
        bid = st["batch_by_file"].get(fid)
        if bid and bid in st["batches"]:
            b = st["batches"][bid]
            entry = b["files"].get(fid)
            if entry is not None and not entry.get("ended"):
                entry["ended"] = True
                b["done"] += 1
            if b["done"] >= b["total"]:
                finalize_batch(bid)
            return
        info = st["files_by_id"].get(fid, {})
        if info.get("origin") != st["cid"]:
            label = Path(str(meta.get("label") or info.get("path") or "File")).name
            console.finish_progress(label)

    def handle(kind: str, payload: Any) -> None:
        try:
            if kind == "need_nick":
                st["nick_ready"].set()
            elif kind == "welcome_ok":
                st["cid"] = payload.get("cid")
                st["nickname"] = payload.get("nickname", "")
                st["participants"] = list(payload.get("participants") or [])
                st["files"] = list(payload.get("files") or [])
                st["files_by_id"] = {
                    f["file_id"]: f for f in st["files"]
                    if isinstance(f, dict) and f.get("file_id")
                }
                for item in payload.get("history") or []:
                    add_chat_line(item)
                console.line(f"Connesso come {console.nick(st['nickname'])} a {host}:{port}")
                st["nick_result"].set()
            elif kind == "chat":
                add_chat_line(payload)
            elif kind in ("system", "notice"):
                text = payload.get("text", "")
                if kind == "notice":
                    st["last_notice"] = text
                    st["nick_result"].set()
                console.line(console.gray(text))
            elif kind == "participants":
                st["participants"] = list(payload.get("participants") or []) if isinstance(payload, dict) else []
            elif kind == "local_file":
                fid = payload["file_id"]
                st["local_paths"][fid] = Path(payload["path"])
                st["pending_local"][fid] = Path(payload["path"])
            elif kind == "file_begin":
                on_file_begin(payload)
            elif kind == "file_saved":
                on_file_saved(payload)
            elif kind == "file_end":
                on_file_end(payload)
            elif kind == "progress":
                console.progress(payload.get("label", ""), int(payload.get("done", 0)), int(payload.get("total", 0)))
            elif kind == "progress_done":
                console.finish_progress(payload.get("label", "Completato"))
            elif kind == "nick_change":
                console.line(console.gray(f"{payload.get('old')} ora si chiama {payload.get('new')} ({payload.get('ip')})"))
                if payload.get("origin") == st["cid"]:
                    st["nickname"] = payload.get("new", st["nickname"])
            elif kind == "banned":
                console.line("Sei stato bannato dal server. Non puoi più inviare messaggi.")
                st["exit"] = True
                st["nick_result"].set()
            elif kind == "conn_lost":
                if not st["exit"]:
                    console.line(console.gray(f"Connessione terminata: {payload}"))
                st["exit"] = True
                st["nick_result"].set()
            elif kind == "upload_error":
                console.line(str(payload))
        except Exception as e:
            console.line(console.gray(f"Errore interno: {e}"))

    def render_participants() -> str:
        people = [p for p in st["participants"] if isinstance(p, dict)]
        if not people:
            return "Nessun partecipante"
        lines = []
        for i, p in enumerate(people, 1):
            nick = str(p.get("nickname", "?"))
            ip = str(p.get("ip", "?"))
            extra = f"  porta {p['port']}" if p.get("port") else ""
            lines.append(f" {i}. {console.nick(nick, ip)}  IP {ip}{extra}")
        return "\n".join(lines)

    def render_files() -> str:
        paths = [f.get("path", "") for f in st["files"] if isinstance(f, dict) and f.get("path")]
        if not paths:
            return "Nessun file inviato"
        return "files/\n" + "\n".join(render_tree(paths))

    threading.Thread(target=client.reader_loop, args=(handle,), daemon=True).start()
    st["nick_ready"].wait(5)

    while st["cid"] is None and not st["exit"]:
        try:
            nick = input("Inserisci il tuo nickname: ").strip()
        except (EOFError, KeyboardInterrupt):
            client.disconnect()
            return
        if not nick:
            continue
        st["last_notice"] = ""
        st["nick_result"].clear()
        try:
            client.send({"type": "nick", "nickname": nick})
        except OSError as e:
            print(f"Errore: {e}")
            client.disconnect()
            return
        st["nick_result"].wait(3)
        if st["cid"] is None and st["last_notice"]:
            print(st["last_notice"])

    if st["exit"] or st["cid"] is None:
        client.disconnect()
        return

    def read_prompt() -> str:
        console.show_prompt()
        try:
            return input()
        finally:
            console.end_prompt()

    try:
        while not st["exit"]:
            try:
                line = read_prompt()
            except (EOFError, KeyboardInterrupt):
                break
            text = line.strip()
            if not text:
                continue
            low = text.lower()
            if low in ("exit", "/quit"):
                break
            if low == "/list":
                console.line(render_participants())
                continue
            if low == "/filetree":
                console.line(render_files())
                continue
            if low == "/help":
                for hl in (
                    "Comandi: /send_files <file o cartella>  |  /list  |  /fileTree  |  /nick <nome>  |  /ban <ip> <codice>  |  /help  |  exit",
                    "La barra di avanzamento dei file compare sotto i messaggi; le immagini Sixel vengono mostrate nella console.",
                ):
                    console.line(hl)
                continue
            arg = parse_send_files(text)
            if arg is not None:
                if not arg:
                    console.line("Uso: /send_files <percorso file o cartella>")
                    continue
                threading.Thread(target=client.send_files, args=(arg, handle), daemon=True).start()
                continue
            try:
                client.send({"type": "chat", "text": text})
            except OSError as e:
                console.line(f"Invio non riuscito: {e}")
    finally:
        st["exit"] = True
        client.disconnect()


def run_plain_server(host: str, port: int, admin_code: str | None = None) -> None:
    """Server senza TUI: log a schermo e comandi da console (Admin>)."""
    console = PlainConsole("Admin> ")
    st: dict[str, Any] = {"files": {}, "batches": {}, "batch_by_file": {}}

    def handle(kind: str, payload: Any) -> None:
        try:
            if kind == "connect":
                if payload.get("banned"):
                    console.line(console.gray(f"Connessione rifiutata (IP bannato): {payload.get('ip')}"))
            elif kind == "join":
                console.line(console.gray(f"{payload.get('nickname')} è entrato ({payload.get('ip')}:{payload.get('port')})"))
            elif kind == "leave":
                console.line(console.gray(f"{payload.get('nickname')} è uscito ({payload.get('ip')})"))
            elif kind == "ban":
                console.line(console.gray(f"IP {payload.get('ip')} bannato."))
            elif kind == "nick":
                console.line(console.gray(f"{payload.get('old')} ora si chiama {payload.get('new')} ({payload.get('ip')})"))
            elif kind == "chat":
                ip = str(payload.get("ip", "?"))
                nick = str(payload.get("nickname", "?"))
                console.line(f"{console.gray(f'[{ip}]')} {console.nick(nick, ip)}: {payload.get('text', '')}")
            elif kind == "file_begin":
                fid = payload.get("file_id", "")
                st["files"][fid] = payload
                try:
                    count = int(payload.get("batch_count") or 1)
                except Exception:
                    count = 1
                label = payload.get("batch_label") or payload.get("path", "")
                if count > 1:
                    bid = str(payload.get("batch_id") or "batch")
                    b = st["batches"].get(bid)
                    if b is None:
                        b = {
                            "label": label, "total": count, "done": 0, "ended": set(),
                            "sender": payload.get("sender_nick") or payload.get("sender_ip") or "?",
                        }
                        st["batches"][bid] = b
                    st["batch_by_file"][fid] = bid
                else:
                    sender = str(payload.get("sender_nick") or payload.get("sender_ip") or "?")
                    console.line(
                        f"📎 {console.nick(sender, str(payload.get('sender_ip', '')))} ha inviato "
                        f"{payload.get('path', '?')} ({format_size(int(payload.get('size') or 0))})"
                    )
            elif kind == "file_progress":
                console.progress(payload.get("path", ""), int(payload.get("done", 0)), int(payload.get("total", 0)))
            elif kind == "file_end":
                fid = str(payload.get("file_id", ""))
                bid = st["batch_by_file"].pop(fid, None)
                if bid and bid in st["batches"]:
                    b = st["batches"][bid]
                    if fid not in b["ended"]:
                        b["ended"].add(fid)
                        b["done"] += 1
                    if b["done"] >= b["total"]:
                        st["batches"].pop(bid, None)
                        console.line(console.gray(f"{b['sender']} ha inviato la cartella {b['label']} ({b['done']} file)"))
                        console.finish_progress(b["label"])
                else:
                    console.finish_progress(Path(str(payload.get("path") or "File")).name)
            elif kind == "upload_error":
                console.line(str(payload))
        except Exception as e:
            console.line(console.gray(f"Errore interno: {e}"))

    server = ChatServer(host, port, handle, admin_code)
    try:
        server.start()
    except OSError as e:
        print(f"Impossibile avviare il server su {host}:{port}: {e}")
        return
    print(f"Server in ascolto su {host}:{port}")
    print(f"Admin code: {server.admin_code}")
    ips = local_ip_addresses()
    if ips:
        print("IP locali di questo PC: " + ", ".join(ips))
    print(f"Port forwarding: inoltra la porta TCP {port} del router verso l'IP locale di questo PC.")
    print("Comandi: /ban <ip> | /say <messaggio> | /list | /fileTree | /help | exit")
    try:
        while True:
            try:
                console.show_prompt()
                try:
                    line = input()
                finally:
                    console.end_prompt()
            except EOFError:
                while server.running:
                    time.sleep(0.5)
                break
            except KeyboardInterrupt:
                break
            text = line.strip()
            if not text:
                continue
            low = text.lower()
            if low in ("exit", "/quit"):
                break
            if low == "/list":
                people = server.participants()
                if not people:
                    console.line("Nessun partecipante")
                else:
                    for p in people:
                        console.line(f" {console.nick(str(p['nickname']), str(p['ip']))}  IP {p['ip']}:{p.get('port', '')}")
                continue
            if low == "/filetree":
                paths = [f.get("path", "") for f in server.files_snapshot() if f.get("path")]
                console.line("files/\n" + "\n".join(render_tree(paths)) if paths else "Nessun file inviato")
                continue
            if low == "/help":
                console.line("Comandi: /ban <ip> | /say <messaggio> | /list | /fileTree | /help | exit")
                continue
            if low.startswith("/ban"):
                parts = text.split()
                if len(parts) != 2:
                    console.line("Uso: /ban <ip>")
                    continue
                server.ban(parts[1].strip("[]"))
                continue
            if low.startswith("/say "):
                msg = text[5:].strip()
                if msg:
                    server.say(msg)
                continue
            console.line("Comando non riconosciuto. Usa /help.")
    finally:
        server.stop()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def run_client(folder: Path) -> None:
    ap = argparse.ArgumentParser(description="Client chat (TUI Textual, oppure --no-ux per la console classica)")
    ap.add_argument("--ip", default=None, help="IP o dominio del server (default: config.ini)")
    ap.add_argument("--port", type=int, default=None, help="porta TCP del server (default: config.ini)")
    ap.add_argument("--width", type=int, default=800, help="larghezza massima immagini Sixel in pixel")
    ap.add_argument("--no-ux", action="store_true", help="niente TUI: chat in console classica con barra di avanzamento file")
    args = ap.parse_args()

    cp = load_config(folder)
    host = (args.ip or os.environ.get("CHAT_IP_SERVER") or config_value(cp, "client", "ip_server", "")).strip()
    port_text = config_value(cp, "client", "port", str(PORT_DEFAULT))
    try:
        port = args.port or int(port_text)
    except ValueError:
        port = PORT_DEFAULT

    if host.upper() in PLACEHOLDER_HOSTS:
        print("Imposta 'ip_server' in config.ini (oppure usa --ip o la variabile CHAT_IP_SERVER)")
        print("con l'IP pubblico o il dominio del PC server.")
        sys.exit(1)

    client = ChatClient(host, port, folder)
    try:
        client.connect()
    except OSError as e:
        print(f"Connessione a {host}:{port} non riuscita: {e}")
        print("Controlla che il server sia avviato, che l'IP in config.ini sia giusto e che il port forwarding TCP sia attivo.")
        sys.exit(1)

    if args.no_ux:
        run_plain_client(client, host, port, args.width)
        return

    sixel_ok = detect_sixel_support()
    if sixel_ok:
        pre_probe_terminal()
    app = ClientChatApp(client, host, port, sixel_supported=sixel_ok, max_width=args.width)
    app.run()


def run_server(folder: Path) -> None:
    ap = argparse.ArgumentParser(description="Server chat (TUI Textual, oppure --no-ux per la console classica)")
    ap.add_argument("--bind", default=None, help="indirizzo di ascolto (default: config.ini, 0.0.0.0)")
    ap.add_argument("--port", type=int, default=None, help="porta TCP (default: config.ini)")
    ap.add_argument("--admin-code", default=None, help="codice admin fisso (default: generato casualmente)")
    ap.add_argument("--width", type=int, default=800, help="larghezza massima immagini Sixel in pixel")
    ap.add_argument("--no-ux", action="store_true", help="niente TUI: server in console classica")
    args = ap.parse_args()

    cp = load_config(folder)
    host = (args.bind or config_value(cp, "server", "bind", "0.0.0.0")).strip() or "0.0.0.0"
    port_text = config_value(cp, "server", "port", str(PORT_DEFAULT))
    try:
        port = args.port or int(port_text)
    except ValueError:
        port = PORT_DEFAULT

    if args.no_ux:
        run_plain_server(host, port, args.admin_code)
        return

    sixel_ok = detect_sixel_support()
    if sixel_ok:
        pre_probe_terminal()
    app = ServerChatApp(host, port, args.admin_code, sixel_supported=sixel_ok, max_width=args.width)
    app.run()


if __name__ == "__main__":
    print("Questo modulo viene usato da chat_server.py e chat_client.py.")
