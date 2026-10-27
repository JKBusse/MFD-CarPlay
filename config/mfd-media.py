#!/usr/bin/env python3
"""Hands what LIVI plays to the MFA (ESP32) over Wi-Fi.

Follows the now playing in LIVI's core socket and serves it on TCP port 4010 as
text lines, one field per line, the way LIVI's own USB bridge writes them:

    media title <text>
    media artist <text>
    media album <text>
    media app <text>
    media duration <ms>          empty while unknown
    media position <ms>          where the track was when the phone last said,
                                 a client counts on from there while it plays
    media playing true|false
    cover <id> <w> <h> <bytes>   followed by <bytes> of RGB332, row by row
    cover none
    ping                         every 5 s, a client that hears nothing for
                                 longer can take the connection as lost

A new client gets every field, afterwards only what changed. A client may send
one line first, within 2 s:

    hello cover=<px> text=ascii

cover sets the edge of the square cover (default 120, 0 sends none), text=ascii
spells the texts in ASCII for fonts without umlauts (Ä becomes Ae).
"""

import asyncio
import base64
import io
import json
import os
import re
import tempfile
import unicodedata
import zlib
from pathlib import Path

from PIL import Image, ImageOps

PORT = int(os.environ.get("MFD_MEDIA_PORT", "4010"))
# LIVI refuses a client of another protocol and names its own, so this is only
# where the handshake starts (LIVI 9.4 speaks 5, its main branch 11).
FIRST_PROTOCOL = 11
CLIENT_NAME = "mfd-media"
RETRY_S = 2
PING_S = 5
HELLO_WAIT_S = 2
MAX_FRAME = 16 << 20
MAX_TEXT = 150
DEFAULT_COVER = 120
MAX_COVER = 320
# A client that does not take its data (gone without a goodbye) is dropped
MAX_BACKLOG = 256 << 10

TEXTS = [("title", "media title"), ("artist", "media artist"),
         ("album", "media album"), ("app", "media app")]
ASCII_SPELLING = str.maketrans({
    "ä": "ae", "ö": "oe", "ü": "ue", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue", "ß": "ss",
    "–": "-", "—": "-", "‘": "'", "’": "'", "‚": ",", "“": '"', "”": '"',
    "„": '"', "…": "...", " ": " ",
})


def log(text):
    print(f"[mfd-media] {text}", flush=True)


# ---- LIVI's core socket ----
# A frame is a 4 byte little-endian length and that much JSON. After hello the
# core sends the whole state (welcome), then patches of it.

def core_socket_paths():
    if os.environ.get("LIVI_CORE_SOCKET"):
        return [Path(os.environ["LIVI_CORE_SOCKET"])]
    uid = os.getuid()
    dirs = []
    if os.environ.get("XDG_RUNTIME_DIR"):
        dirs.append(Path(os.environ["XDG_RUNTIME_DIR"]) / "livi")
    dirs.append(Path(f"/run/user/{uid}/livi"))
    dirs.append(Path(tempfile.gettempdir()) / f"livi-{uid}")
    return [d / "core.sock" for d in dirs]


def frame(msg):
    data = json.dumps(msg).encode()
    return len(data).to_bytes(4, "little") + data


async def read_frame(reader):
    size = int.from_bytes(await reader.readexactly(4), "little")
    if size > MAX_FRAME:
        raise ValueError(f"frame of {size} bytes")
    return json.loads(await reader.readexactly(size))


def patched(now_playing, op):
    """now_playing after one patch op, only ops on nowPlaying matter."""
    path = op.get("path") or []
    setting = op.get("op") == "set"
    if not path:
        return (op.get("value") or {}).get("nowPlaying") if setting else now_playing
    if path[0] != "nowPlaying":
        return now_playing
    if len(path) == 1:
        return op.get("value") if setting else None
    fields = dict(now_playing or {})
    if setting:
        fields[path[1]] = op.get("value")
    else:
        fields.pop(path[1], None)
    return fields


async def follow_livi(media):
    protocol = FIRST_PROTOCOL
    shown = None
    while True:
        path = next((p for p in core_socket_paths() if p.exists()), None)
        if path is None:
            media.update(None)
            if shown != "absent":
                log("waiting for LIVI's core socket")
                shown = "absent"
            await asyncio.sleep(RETRY_S)
            continue
        again_now = False
        writer = None
        try:
            reader, writer = await asyncio.open_unix_connection(str(path))
            writer.write(frame({"type": "hello", "protocol": protocol, "client": CLIENT_NAME}))
            await writer.drain()
            now_playing = None
            while True:
                msg = await read_frame(reader)
                kind = msg.get("type")
                if kind == "refused":
                    reason = str(msg.get("reason", ""))
                    speaks = re.search(r"protocol (\d+)", reason)
                    if speaks and int(speaks.group(1)) != protocol:
                        protocol = int(speaks.group(1))
                        again_now = True
                        break
                    raise ConnectionError(f"refused: {reason}")
                if kind == "welcome":
                    now_playing = (msg.get("state") or {}).get("nowPlaying")
                    if shown != "connected":
                        log(f"connected to LIVI {msg.get('version', '?')} "
                            f"(protocol {protocol}) on {path}")
                        shown = "connected"
                elif kind == "patch":
                    for op in msg.get("ops") or []:
                        now_playing = patched(now_playing, op)
                else:
                    continue
                media.update(now_playing)
        except (OSError, EOFError, ValueError, ConnectionError) as e:
            if shown != str(e):
                log(f"LIVI: {e or type(e).__name__}")
                shown = str(e)
        finally:
            if writer:
                writer.close()
        if not again_now:
            media.update(None)
            await asyncio.sleep(RETRY_S)


# ---- What the MFA gets ----

def clean(value):
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:MAX_TEXT]


def ascii_text(text):
    text = unicodedata.normalize("NFKD", text.translate(ASCII_SPELLING))
    return "".join(c if 32 <= ord(c) < 127 else "?"
                   for c in text if not unicodedata.combining(c))


def millis(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
        return str(round(value))
    return ""


def rows_of(now_playing):
    np = now_playing or {}
    rows = {line: clean(np.get(key)) for key, line in TEXTS}
    rows["media duration"] = millis(np.get("durationMs"))
    rows["media position"] = millis(np.get("elapsedMs"))
    rows["media playing"] = "true" if np.get("playing") is True else "false"
    return rows


def rgb332_palette():
    """Every RGB332 code as the colour the MFA's display shows for it."""
    colours = []
    for code in range(256):
        r3, g3, b2 = code >> 5, (code >> 2) & 7, code & 3
        r5, g6 = r3 << 2 | r3 >> 1, g3 << 3 | g3
        b5 = b2 << 3 | b2 << 1 | b2 >> 1
        colours += [r5 << 3 | r5 >> 2, g6 << 2 | g6 >> 4, b5 << 3 | b5 >> 2]
    palette = Image.new("P", (1, 1))
    palette.putpalette(colours)
    return palette


PALETTE = rgb332_palette()


def cover_pixels(artwork, edge):
    """The artwork cropped square, scaled and dithered, one RGB332 byte per pixel."""
    with Image.open(io.BytesIO(base64.b64decode(artwork))) as image:
        square = ImageOps.fit(image.convert("RGB"), (edge, edge), Image.Resampling.LANCZOS)
    return square.quantize(palette=PALETTE, dither=Image.Dither.FLOYDSTEINBERG).tobytes()


class Client:
    def __init__(self, writer):
        self.writer = writer
        self.edge = DEFAULT_COVER
        self.ascii = False
        self.sent = {}
        self.cover = None

    def hello(self, line):
        words = line.decode(errors="replace").split()
        if not words or words[0] != "hello":
            return
        for word in words[1:]:
            key, _, value = word.partition("=")
            if key == "cover" and value.isdigit():
                self.edge = min(int(value), MAX_COVER)
                self.cover = None
            elif key == "text":
                self.ascii = value == "ascii"
                self.sent.clear()

    def send(self, data):
        if self.writer.transport.get_write_buffer_size() > MAX_BACKLOG:
            self.writer.close()
            return
        self.writer.write(data)

    def line(self, text):
        self.send(text.encode() + b"\n")


class Media:
    def __init__(self):
        self.rows = rows_of(None)
        self.artwork = None
        self.cover_id = None
        self.covers = {}
        self.clients = set()

    def update(self, now_playing):
        self.rows = rows_of(now_playing)
        artwork = (now_playing or {}).get("artwork")
        artwork = artwork if isinstance(artwork, str) and artwork else None
        if artwork != self.artwork:
            self.artwork = artwork
            self.cover_id = f"{zlib.crc32(artwork.encode()):08x}" if artwork else None
            self.covers.clear()
        for client in list(self.clients):
            self.push(client)

    def cover_for(self, edge):
        if edge not in self.covers:
            try:
                self.covers[edge] = cover_pixels(self.artwork, edge)
            except Exception as e:  # anything the phone sends that is no picture
                log(f"cover not readable: {e}")
                self.covers[edge] = None
        return self.covers[edge]

    def push(self, client):
        for field, value in self.rows.items():
            if client.ascii:
                value = ascii_text(value)
            if client.sent.get(field) != value:
                client.sent[field] = value
                client.line(f"{field} {value}")
        cover_id = self.cover_id if client.edge else None
        if client.cover == cover_id:
            return
        client.cover = cover_id
        pixels = self.cover_for(client.edge) if cover_id else None
        if pixels is None:
            client.line("cover none")
        else:
            edge = client.edge
            client.send(f"cover {cover_id} {edge} {edge} {len(pixels)}\n".encode() + pixels)

    async def serve(self, reader, writer):
        peer = writer.get_extra_info("peername")
        client = Client(writer)
        log(f"{peer[0] if peer else '?'} connected")
        try:
            try:
                client.hello(await asyncio.wait_for(reader.readline(), HELLO_WAIT_S))
            except asyncio.TimeoutError:
                pass
            self.clients.add(client)
            self.push(client)
            while line := await reader.readline():
                client.hello(line)
                self.push(client)
        except (OSError, ValueError):
            pass
        finally:
            self.clients.discard(client)
            writer.close()
            log(f"{peer[0] if peer else '?'} gone")

    async def ping(self):
        while True:
            await asyncio.sleep(PING_S)
            for client in list(self.clients):
                client.line("ping")


async def main():
    media = Media()
    server = await asyncio.start_server(media.serve, port=PORT)
    log(f"listening on port {PORT}")
    async with server:
        await asyncio.gather(server.serve_forever(), follow_livi(media), media.ping())


if __name__ == "__main__":
    asyncio.run(main())
