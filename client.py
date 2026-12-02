"""
Voice-Over-IP terminal client.

Connects to the VoIP server over TCP, registers a username, and displays a
live-updating menu of the other users currently online. The user interacts
with the client through slash commands typed at the "> " prompt (see
HELP_TEXT for the full list).

Protocol overview:
    All messages exchanged with the server are JSON objects encoded as UTF-8,
    one per line (newline-delimited JSON). Every message has a "type" field.

    Handshake:
        1. server -> client: {"type": "connect"}
        2. client -> server: {"type": "register", "username": <str>}
        3. server -> client: {"type": "welcome", "client_id": <int>, "server_id": <server_id>}
                         or  {"type": "error", "exception": <str>}

    After the handshake:
        server -> client: {"type": "client_list", "clients": [{"username", "id"}, ...]}
        server -> client: {"type": "error", "exception": <str>}
        server -> client: {"type": "call_mgmt", "handle": <handle>, ...}
            where <handle> is "call" (with "caller_id"), "accept_call",
            "reject_call" or "end_call"
        client -> server: {"type": "client_request", "command": <command>}
            where <command> is "refresh", "call" (with "caller_id" and
            "call_id"), "accept", "reject" or "end"

    See FRAMES.md for the full message reference.

Media (UDP):
    While IN_CALL, both sides stream the WAV file to the server's UDP relay
    (SERVER_HOST, server_id), which forwards each datagram unchanged to the
    call partner. Each datagram is a 12-byte header (uint32 sequence number,
    uint64 send time in ms, network byte order) followed by raw PCM bytes.
    When the call ends, the received audio is saved as received_<id>.wav
    and a summary of loss, duplicates, reordering and delay is shown.

Threading model:
    The main thread reads user input and sends commands. A background daemon
    thread (recvLoop) receives server messages and redraws the menu. Both
    threads draw to the terminal, so screen output is guarded by
    Client.screen_lock. Both threads also read and change the call state,
    so every check-and-update of it happens inside Client.state_lock.
    Lock order is always state_lock, then screen_lock (taken inside
    redrawMenu), which keeps the two threads from deadlocking.

    During a call two more daemon threads run: senderLoop and receiverLoop.
    They are started by start_media() and told to stop by stop_media(),
    which only sets an Event, so both are safe to call while holding
    state_lock. The media threads never take state_lock themselves.
"""

import argparse
import json
import os
import select
import socket
import struct
import subprocess
import sys
import threading
import time
import wave
from enum import Enum, auto
from time import sleep
from typing import NoReturn

# Address of the VoIP server to connect to.
SERVER_HOST = "127.0.0.1"
SERVER_PORT = 5789

# UDP media header: uint32 sequence number + uint64 send time in ms,
# network byte order (12 bytes). See FRAMES.md.
UDP_HEADER = struct.Struct("!IQ")
MAX_DATAGRAM = 1400
# How long the receiver blocks in recvfrom before re-checking the stop flag.
RECV_TIMEOUT = 0.5
# Maximum number of missing sequence numbers listed in the call summary.
MAX_MISSING_SHOWN = 20

# Folder containing this script; the WAV input and output files live here,
# regardless of the directory the client is launched from.
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_WAV = "sunsets.wav"

# Text shown when the user enters the /help command.
HELP_TEXT = """List of client commands:

- /help       :  displays this list of client commands

- /refresh    :  refreshes the list of online clients on the main menu

- /call <id>  :  places a call to the client with the specified id

- /accept     :  accepts an incoming call

- /reject     :  rejects an incoming call

- /end        :  ends an ongoing call

- /quit       :  disconnects the client from the server and exits the program

Entering anything not on this list into the client command prompt will result in an unknown command error."""

class CallState(Enum):
    """
    Call lifecycle of a client.

    IDLE        -> RINGING_OUT  (user runs /call)
    IDLE        -> RINGING_IN   (server sends call_mgmt "call")
    RINGING_OUT -> IN_CALL      (server sends "accept_call")
    RINGING_OUT -> IDLE         (server sends "reject_call" or "end_call")
    RINGING_IN  -> IN_CALL      (user runs /accept)
    RINGING_IN  -> IDLE         (user runs /reject, or server sends "end_call")
    IN_CALL     -> IDLE         (user runs /end, or server sends "end_call")
    IN_CALL     -> (exit)       (user runs /quit, or the server disconnects)

    Every transition into IN_CALL calls start_media(); every transition out
    of IN_CALL calls stop_media().
    """
    IDLE = auto()
    RINGING_OUT = auto()
    RINGING_IN = auto()
    IN_CALL = auto()

class Client:
    """
    Holds the connection and session state for a single client.

    Attributes:
        sock: TCP socket connected to the server.
        buffer: Bytes received from the server that have not yet been parsed
            into a complete newline-terminated message.
        id: Client ID assigned by the server in the "welcome" message
            (-1 until registration succeeds). Also used as the local UDP
            port for voice traffic, so it must be in 49152-65534.
        username: Display name chosen by the user.
        clients: Most recent list of online users sent by the server; each
            entry is a dict with "username" and "id" keys.
        screen_lock: Serializes terminal output between the main (input)
            thread and the receiver thread.
        quitting: Set when the user has asked to quit, so the receiver
            thread knows the disconnect was intentional.
        server_gone: Set by the receiver thread when the server closes the
            connection unexpectedly.
        call_state: Where the client is in the call lifecycle (see
            CallState). Read and written by both threads, so only touch it
            while holding state_lock.
        peer_id: ID of the other client in an outgoing or active call
            (None when idle or while an incoming call is ringing).
        pending_caller: ID of the client calling us while RINGING_IN
            (None otherwise).
        state_lock: Guards call_state, peer_id and pending_caller so each
            check-then-update happens atomically.
        udp_sock: UDP socket bound to port `id` for sending and receiving
            voice data (None until the handshake succeeds).
        server_id: The server's UDP relay port, sent in the "welcome"
            message (None until the handshake succeeds).
        media_stop: Stop flag for the current call's sender/receiver
            threads (set = stop). start_media() replaces it with a fresh
            Event each call, so threads from an old call can never be
            revived by a new one.
        media_threads: The sender and receiver threads of the most recent
            call (empty if no call has started).
        sender_stats: Counts saved by the sender thread when it finishes
            ("sent", "skipped", "bytes_sent"); None while it is running.
        wav_path: Absolute path of the WAV file streamed during calls.
        wav_params: wave params (nchannels, sampwidth, framerate, ...) of
            that file; also used to write the received file.
        drop_every: Skip sending every Nth packet to simulate loss
            (0 = never drop).
        frames_per_chunk: Audio frames carried in one datagram.
        chunk_seconds: Playback time of one chunk; used to pace sending.
    """

    sock: socket.socket
    buffer: bytearray
    id: int
    username: str
    clients: list
    screen_lock: threading.Lock
    quitting: threading.Event
    server_gone: threading.Event
    call_state: CallState
    peer_id: int | None
    pending_caller: int | None
    state_lock: threading.Lock
    udp_sock: socket.socket | None
    server_id: int | None
    media_stop: threading.Event
    media_threads: list
    sender_stats: dict | None
    wav_path: str
    wav_params: wave._wave_params | None
    drop_every: int
    frames_per_chunk: int
    chunk_seconds: float

    def __init__(self, sock: socket.socket) -> None:
        """Initializes a new Client instance."""

        self.sock = sock
        self.buffer = bytearray()
        self.id = -1
        self.username = ''
        self.clients = []
        self.screen_lock = threading.Lock()
        self.quitting = threading.Event()
        self.server_gone = threading.Event()
        self.call_state = CallState.IDLE
        self.peer_id = None
        self.state_lock = threading.Lock()
        self.pending_caller = None
        self.udp_sock = None
        self.server_id = None
        self.media_stop = threading.Event()
        self.media_stop.set()   # No call yet, so media starts out stopped.
        self.media_threads = []
        self.sender_stats = None
        self.wav_path = ''
        self.wav_params = None
        self.drop_every = 0
        self.frames_per_chunk = 0
        self.chunk_seconds = 0.0

    def send_msg(self, msg: dict) -> None:
        """
        Sends a message from the client to the server.

        The message is serialized as JSON and terminated with a newline so the
        server can split the TCP stream into individual messages.

        Args:
            msg: The message to send; must be JSON-serializable and should
                include a "type" field.

        Raises:
            OSError: If the socket is closed or the send fails.
        """
        text = json.dumps(msg) + "\n"
        self.sock.sendall(text.encode("utf-8"))

    def recv_msg(self):
        """
        Receives messages from the server and handles the buffer.

        Reads from the socket until at least one complete newline-terminated
        message is buffered, then removes that line from the buffer and
        decodes it as JSON. Any extra bytes after the newline are kept in the
        buffer for the next call. Lines that are not valid JSON are skipped
        and the next message is read instead.

        Returns:
            The decoded message (normally a dict), or None if the connection
            was closed by the server or the socket raised an error.
        """
        # Keep reading until the buffer holds at least one full message.
        while (b"\n" not in self.buffer):
            try:
                chunk = self.sock.recv(4096)
            except OSError:
                return None

            # An empty read means the server closed the connection.
            if (chunk == b''):
                return None
            self.buffer += chunk

        # Split off the first complete line; keep the remainder buffered.
        line, buffer = self.buffer.split(b"\n", 1)
        self.buffer = buffer

        try:
            return json.loads(line.decode("utf-8"))
        except json.JSONDecodeError:
            # Ignore malformed lines and try the next message.
            return self.recv_msg()

def askUsername() -> str:
    """
    Prompts the user for a username until a non-empty one is entered.

    Leading/trailing whitespace is removed and the name is truncated to at
    most 10 characters (the width of the username column in the menu).

    Returns:
        The cleaned-up username.
    """
    while (True):
        username = input("Please enter a username: \n").strip()[:10].strip()
        if (username != ''):
            break

    return username

def clearTerminal() -> None:
    """
    Clears the terminal screen using the platform's clear command
    ("cls" on Windows, "clear" elsewhere).

    Exits the program via fail() if the clear command returns an error.
    """
    try:
        if (os.name == "nt"):
            subprocess.run(["cmd", "/c", "cls"], check=True)
        else:
            subprocess.run(["clear"], check=True)
    except subprocess.CalledProcessError as e:
        fail(f"Command failed with exit code {e.returncode}\nError details: {e.stderr}")

def fail(reason: str | None) -> NoReturn:
    """
    Prints an error message, pauses so the user can read it, and exits the
    program with status code 1.

    Args:
        reason: The message to display before exiting.
    """
    print(reason)
    sleep(5)
    sys.exit(1)

def parseArgs() -> argparse.Namespace:
    """
    Parses the command-line options.

    Options:
        --drop-every N: skip sending every Nth media packet to simulate
            packet loss (default 0 = never drop).
        --wav NAME: WAV file to stream during calls, relative to the folder
            client.py is in (default: sunsets.wav).

    Returns:
        The parsed options (drop_every, wav).
    """
    parser = argparse.ArgumentParser(description="Voice-Over-IP terminal client.")
    parser.add_argument("--drop-every", type=int, default=0, metavar="N",
                        help="skip sending every Nth audio packet to simulate loss (0 = never drop)")
    parser.add_argument("--wav", default=DEFAULT_WAV, metavar="NAME",
                        help=f"WAV file to stream during calls, relative to the client's folder (default: {DEFAULT_WAV})")
    args = parser.parse_args()
    if (args.drop_every < 0):
        parser.error("--drop-every must be 0 or a positive integer")
    return args

def loadWav(name: str) -> tuple[str, wave._wave_params]:
    """
    Resolves the WAV file next to client.py and checks that it can be read.

    Done once at startup so a missing or invalid file stops the program
    right away instead of in the middle of a call.

    Args:
        name: File name (or path) of the WAV file, relative to SCRIPT_DIR.

    Returns:
        The absolute path and the file's wave params.
    """
    path = os.path.join(SCRIPT_DIR, name)
    try:
        with wave.open(path, "rb") as wav:
            params = wav.getparams()
    except FileNotFoundError:
        fail(f"Audio file not found: {path}")
    except (wave.Error, EOFError, OSError) as e:
        fail(f"Not a valid WAV file: {path} ({e})")
    if (params.nframes == 0):
        fail(f"WAV file has no audio: {path}")
    return path, params

def nowMs() -> int:
    """Returns the current wall-clock time in milliseconds (for packet timestamps)."""
    return int(time.time() * 1000)

def drawMenu(client: Client):
    """
    Prints the main menu: a welcome line with the client's username and ID,
    followed by a table of the other users currently online.

    Args:
        client: The client whose username, ID and online-user list are shown.
    """
    print(f"Welcome, {client.username}\nClient ID: {client.id}\nSTATUS: {client.call_state.name}")
    print("======================")
    print("|    Online Users    |")
    print("======================")
    if (not client.clients):
        print("| No one else online |")
    for user in client.clients:
        print(f"| {user.get("username", "?"):<10} | {user.get("id", "?"):<5} |")
    print("======================")

def redrawMenu(client: Client, notice: str):
    """
    Clears the screen and redraws the main menu, optionally followed by a
    notice, then shows the "> " input prompt again.

    Holds client.screen_lock while drawing so the main thread and the
    receiver thread don't interleave their output.

    Args:
        client: The client whose menu should be drawn.
        notice: Extra text to print under the menu (e.g. help text or an
            error message). Pass "" to show no notice.
    """
    with client.screen_lock:
        clearTerminal()
        drawMenu(client)
        if (notice != ""):
            print(notice)
        print("> ", end="", flush=True)

def start_media(client: Client) -> None:
    """
    Starts streaming audio for a call that just became IN_CALL.

    Starts a sender thread and a receiver thread (both daemons). Each call
    gets its own fresh stop Event rather than clearing the old one, so
    threads from a previous call that have not noticed their stop flag yet
    can't be brought back to life.

    Safe to call while holding state_lock (it only starts threads).

    Args:
        client: The client whose call is starting.
    """
    stop = threading.Event()
    client.media_stop = stop
    client.sender_stats = None
    sender = threading.Thread(target=senderLoop, args=(client, stop), daemon=True)
    receiver = threading.Thread(target=receiverLoop, args=(client, stop, sender), daemon=True)
    client.media_threads = [sender, receiver]
    sender.start()
    receiver.start()

def stop_media(client: Client) -> None:
    """
    Signals the current call's media threads to stop.

    Only sets the stop flag; it does not wait for the threads, so it is safe
    to call while holding state_lock. The receiver writes the received WAV
    file and shows the call summary on its own once it stops. Calling this
    when no call is running does nothing.

    Args:
        client: The client whose call is ending.
    """
    client.media_stop.set()

def wait_media(client: Client, timeout: float) -> None:
    """
    Waits for the media threads to finish (e.g. so the received WAV file is
    fully written before the program exits).

    Must NOT be called while holding state_lock or screen_lock: the receiver
    takes screen_lock to show its summary.

    Args:
        client: The client whose media threads to wait for.
        timeout: Maximum seconds to wait for each thread.
    """
    for thread in client.media_threads:
        thread.join(timeout)

def senderLoop(client: Client, stop: threading.Event) -> None:
    """
    Media sender; runs on its own daemon thread during a call.

    Reads the WAV file in chunks of client.frames_per_chunk frames and sends
    each one to the server's UDP relay as header(seq, now_ms) + audio bytes,
    paced at real-time speed. With --drop-every N, every Nth sequence number
    is used up but never sent, which leaves a gap the receiver can detect.

    Stops when `stop` is set, the file runs out, or the socket is closed.
    Saves its counts in client.sender_stats for the call summary.

    Args:
        client: The client in the call.
        stop: This call's stop flag.
    """
    # Set during the handshake, before any call can start.
    sock = client.udp_sock
    if (sock is None):
        return

    relay = (SERVER_HOST, client.server_id)
    seq = sent = skipped = bytes_sent = 0
    next_send = time.monotonic()

    try:
        with wave.open(client.wav_path, "rb") as wav:
            while (not stop.is_set()):
                chunk = wav.readframes(client.frames_per_chunk)
                if (not chunk):
                    break   # Whole file sent.

                if (client.drop_every and (seq + 1) % client.drop_every == 0):
                    skipped += 1   # Sequence number used up but never sent
                else:
                    packet = UDP_HEADER.pack(seq, nowMs()) + chunk
                    try:
                        sock.sendto(packet, relay)
                    except OSError:
                        break   # Socket closed (e.g. /quit).
                    sent += 1
                    bytes_sent += len(packet)
                seq += 1

                # Pace against a running deadline so sleep overshoot doesn't
                # add up over the call. If we fall far behind (e.g. the
                # process stalled), resync instead of sending a big burst.
                next_send += client.chunk_seconds
                delay = next_send - time.monotonic()
                if (delay > 0):
                    sleep(delay)
                elif (delay < -0.5):
                    next_send = time.monotonic()
    except (OSError, EOFError, wave.Error):
        pass    # File became unreadable mid-call; report what was sent.

    client.sender_stats = {"sent": sent, "skipped": skipped, "bytes_sent": bytes_sent}

def drainUdp(sock: socket.socket) -> None:
    """
    Discards every datagram already queued on the socket, without waiting
    for more. Used at the end of a call so late packets from it can't leak
    into the next call's recording.

    Args:
        sock: The UDP socket to drain.
    """
    try:
        while (select.select([sock], [], [], 0)[0]):
            sock.recvfrom(2048)
    except (OSError, ValueError):
        pass    # Socket closed or reset; nothing left to drain.

def formatMissing(missing: list) -> str:
    """Returns the missing sequence numbers as text, shortened if the list is long."""
    if (not missing):
        return "none"
    shown = ", ".join(str(seq) for seq in missing[:MAX_MISSING_SHOWN])
    extra = len(missing) - MAX_MISSING_SHOWN
    return shown + (f", ... (+{extra} more)" if extra > 0 else "")

def receiverLoop(client: Client, stop: threading.Event, sender: threading.Thread) -> None:
    """
    Media receiver; runs on its own daemon thread during a call.

    Receives datagrams from the server's relay until `stop` is set,
    ignoring any that don't come from the relay address or are shorter
    than the header. Tracks duplicates, out-of-order arrivals and one-way
    delay (receive time minus the header's send time).

    When the call ends it writes received_<client.id>.wav (same format as
    the sent file) with each missing chunk replaced by silence, then shows a
    summary of sent/received/missing packets, duplicates, reordering and
    delay.

    Args:
        client: The client in the call.
        stop: This call's stop flag.
        sender: This call's sender thread (waited on briefly so its counts
            can be included in the summary).
    """
    # Both are set during startup/handshake, before any call can start.
    sock = client.udp_sock
    params = client.wav_params
    if (sock is None or params is None):
        return

    relay = (SERVER_HOST, client.server_id)
    got = {}
    dupes = out_of_order = bytes_recv = 0
    highest = -1
    delays = []

    # Drain socket to make sure no left over datagrams from previous calls are picked up.
    drainUdp(sock)

    try:
        sock.settimeout(RECV_TIMEOUT)
    except OSError:
        stop.set()  # Socket already closed; skip straight to the summary.

    while (not stop.is_set()):
        try:
            data, addr = sock.recvfrom(2048)
        except TimeoutError:
            continue    # Wake up to re-check the stop flag.
        except ConnectionResetError:
            continue    # Windows: an earlier send got ICMP port-unreachable.
        except OSError:
            break       # Socket closed (e.g. /quit).

        # Only accept well-formed packets that came through the relay.
        if (addr[:2] != relay or len(data) < UDP_HEADER.size):
            continue

        seq, sent_ms = UDP_HEADER.unpack_from(data)
        if (seq in got):
            dupes += 1
            continue
        if (seq < highest):
            out_of_order += 1
        highest = max(highest, seq)
        got[seq] = data[UDP_HEADER.size:]
        bytes_recv += len(data)
        delays.append(nowMs() - sent_ms)

    drainUdp(sock)

    # Rebuild the audio: received chunks in sequence order, silence for gaps.
    # Assumes the peer streams the same format (true when everyone sends
    # the same WAV file).
    missing = [seq for seq in range(highest + 1) if seq not in got]
    silence_byte = b"\x80" if params.sampwidth == 1 else b"\x00"   # 8-bit WAV is unsigned
    silence = silence_byte * (client.frames_per_chunk * params.sampwidth * params.nchannels)
    out_path = os.path.join(SCRIPT_DIR, f"received_{client.id}.wav")
    try:
        with wave.open(out_path, "wb") as out:
            out.setnchannels(params.nchannels)
            out.setsampwidth(params.sampwidth)
            out.setframerate(params.framerate)
            for seq in range(highest + 1):
                out.writeframesraw(got.get(seq, silence))   # Header is fixed up on close.
        saved = f"Saved received audio to {out_path}"
    except (OSError, wave.Error) as e:
        saved = f"Could not save received audio to {out_path}: {e}"

    # Give the sender a moment to finish so its counts can be reported.
    sender.join(timeout=2)
    stats = client.sender_stats or {}
    if (delays):
        delay_text = f"avg {sum(delays) / len(delays):.1f} ms, max {max(delays)} ms"
    else:
        delay_text = "n/a"

    summary = "\n".join([
        "Call media summary:",
        (f"  Sent by {client.id} to peer:         {stats.get('sent', '?')} packets ({stats.get('bytes_sent', '?')} bytes), "
         f"{stats.get('skipped', '?')} skipped by --drop-every"),
        f"  Received from peer:     {len(got)} packets ({bytes_recv} bytes)",
        f"  Missing:                {len(missing)} [{formatMissing(missing)}]",
        f"  Duplicates:             {dupes}",
        f"  Out of order:           {out_of_order}",
        f"  Delay:                  {delay_text}",
        f"  {saved}",
    ])

    if (client.quitting.is_set()):
        # The menu is going away; just print the summary.
        with client.screen_lock:
            print("\n" + summary)
    else:
        redrawMenu(client=client, notice=summary)

def recvLoop(client: Client):
    """
    Background receiver loop; runs on its own daemon thread.

    Continuously reads messages from the server and reacts to them:
        - "client_list": replaces client.clients and redraws the menu.
        - "call_mgmt": updates the call state under client.state_lock
            according to the "handle" field ("call", "accept_call",
            "reject_call", "end_call") and redraws the menu with a notice.
        - "error": redraws the menu with the server's error message.
        - anything else: ignored.

    The loop ends when the connection closes. If the user was quitting, it
    exits silently; otherwise it sets client.server_gone and tells the user
    the server disconnected.

    Args:
        client: The connected client to receive messages for.
    """
    while (True):
        msg = client.recv_msg()

        # If server or client disconnects
        if (msg is None):
            # Disconnect was caused by the user running /quit; nothing to report.
            if (client.quitting.is_set()):
                return
            # Otherwise the server went away; stop any call and signal the
            # main thread to exit.
            with client.state_lock:
                stop_media(client)
            client.server_gone.set()
            redrawMenu(client=client, notice="Server disconnected. Press Enter to exit.")
            return

        msg_type = msg.get("type")

        # Server client_list Broadcast
        if (msg_type == "client_list"):
            new_list = msg.get("clients", [])
            # Reject malformed payloads instead of replacing the current list.
            if not isinstance(new_list, list):
                redrawMenu(client=client, notice="Server sent a bad client list.")
                continue

            client.clients = new_list
            redrawMenu(client=client, notice="")

        # Call Management
        elif (msg_type == "call_mgmt"):
            handle = msg.get("handle")

            match handle:
                case "call":
                    # Note: Clients cannot receive calls if client.call_state is not IDLE
                    with client.state_lock:
                        if (client.call_state == CallState.IDLE):
                            client.call_state = CallState.RINGING_IN
                            client.pending_caller = msg.get("caller_id")
                            redrawMenu(client=client, notice=f"Receiving call from {client.pending_caller}. Type /accept or /reject.")
                        else:
                            redrawMenu(client=client, notice="")

                case "accept_call":
                    with client.state_lock:
                        if (client.call_state == CallState.RINGING_OUT):
                            client.call_state = CallState.IN_CALL
                            start_media(client)
                            redrawMenu(client=client, notice=f"In call with {client.peer_id}...")
                        else:
                            redrawMenu(client=client, notice="Server reported an accepted call, but no outgoing call was ringing.")

                case "reject_call":
                    with client.state_lock:
                        if (client.call_state == CallState.RINGING_OUT):
                            client.call_state = CallState.IDLE
                            redrawMenu(client=client, notice=f"{client.peer_id} rejected your call.")
                            client.peer_id = None
                        else:
                            redrawMenu(client=client, notice="Server reported a rejected call, but no outgoing call was ringing.")

                case "end_call":
                    with client.state_lock:
                        if (client.call_state == CallState.IN_CALL):
                            stop_media(client)
                            notice = f"{client.peer_id} ended the call."
                        elif (client.call_state == CallState.RINGING_IN):
                            # The caller hung up before we answered.
                            notice = f"Missed call from {client.pending_caller}."
                        elif (client.call_state == CallState.RINGING_OUT):
                            notice = f"Call to {client.peer_id} was cancelled."
                        else:
                            # Nothing to end; ignore the stray message.
                            continue
                        client.call_state = CallState.IDLE
                        client.peer_id = None
                        client.pending_caller = None
                        redrawMenu(client=client, notice=notice)

                case _:
                    redrawMenu(client=client, notice="Unexpected call_mgmt handle. No call was handled.")

        # If server reported error
        elif (msg_type == "error"):
            redrawMenu(client=client, notice=f"Server error: {msg.get("exception", "unknown")}")

        # Unrecognized message types are ignored.
        else: continue

if __name__ == "__main__":

    # Startup: read options and check the WAV file before anything else, so
    # a missing/invalid file fails now instead of in the middle of a call.
    args = parseArgs()
    wav_path, wav_params = loadWav(args.wav)
    bytes_per_frame = wav_params.sampwidth * wav_params.nchannels
    # Fit as many whole frames as possible in one datagram (header included).
    frames_per_chunk = (MAX_DATAGRAM - UDP_HEADER.size) // bytes_per_frame
    if (frames_per_chunk < 1):
        fail(f"WAV frames are too large ({bytes_per_frame} bytes) to fit in a {MAX_DATAGRAM}-byte packet.")
    chunk_seconds = frames_per_chunk / wav_params.framerate

    # Get a username before connecting
    clearTerminal()
    username = askUsername()

    # Connect to the server (5 second timeout for the initial connect)
    try:
        sock = socket.create_connection((SERVER_HOST, SERVER_PORT), timeout=5)
    except (ConnectionError, TimeoutError) as e:
        fail(f"Could not connect to {SERVER_HOST}:{SERVER_PORT}: {e}")

    # Switch back to blocking mode so recv() waits indefinitely for messages.
    sock.settimeout(None)
    client = Client(sock=sock)

    client.username = username
    client.wav_path = wav_path
    client.wav_params = wav_params
    client.drop_every = args.drop_every
    client.frames_per_chunk = frames_per_chunk
    client.chunk_seconds = chunk_seconds

    # Handshake step 1: server greets client with a "connect" message
    msg = client.recv_msg()

    if (msg is None or (msg.get("type") != "connect")):
        fail(reason="Faulty connection")

    # Handshake step 2: register client username
    client.send_msg({"type": "register", "username": client.username})

    # Handshake step 3: expect "welcome" with the client's assigned ID and server ID, or an error
    msg = client.recv_msg()

    if (msg is None):
        fail(reason="Server closed.")

    elif (msg.get("type") == "error"):
        fail(reason=msg.get("exception"))

    elif (msg.get("type") == "welcome"):
        client_id = msg.get("client_id")
        server_id = msg.get("server_id")
        # client_id is a port in 49152-65534; server_id is the relay port
        # (65535 per FRAMES.md), so it gets its own, wider check.
        if not isinstance(client_id, int) or not (49152 <= client_id <= 65534):
            fail(reason=f"Bad client_id from server: {client_id!r}")
        if not isinstance(server_id, int) or not (1 <= server_id <= 65535):
            fail(reason=f"Bad server_id from server: {server_id!r}")
        client.id = client_id
        client.server_id = server_id

    else:
        fail(reason="Unexpected result, exiting.")

    udp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        udp_socket.bind((SERVER_HOST, client.id))
    except OSError as e:
        fail(f"Could not bind UDP port {client.id}: {e}")
    client.udp_sock = udp_socket

    # Start the background receiver; daemon so it won't block exit
    thread = threading.Thread(target=recvLoop, args=(client,), daemon=True)
    thread.start()

    # Main input loop: read and dispatch user commands
    while (True):
        try:
            line = input().strip()
        except (KeyboardInterrupt, EOFError):
            # Treat Ctrl+C / end-of-input as a request to quit.
            line = "/quit"

        # The receiver thread saw the server disconnect; stop reading input.
        if (client.server_gone.is_set()):
            break

        parts = line.split()
        # Blank input: just redraw the menu and prompt again.
        if not parts:
            redrawMenu(client, notice="")
            continue

        command = parts[0]
        if (command == "/help"):
            redrawMenu(client=client, notice=HELP_TEXT)
        elif (command == "/refresh"):
            # Ask the server to resend the client list; recvLoop redraws on reply.
            try:
                client.send_msg({"type": "client_request", "command": "refresh"})
            except OSError:
                pass

        elif (command == "/call"):
            if (len(parts) < 2 or not parts[1].isdigit()):
                redrawMenu(client=client, notice="Usage: `/call <id>` where <id> is a number from the online users list.")
                continue
            peer_id = int(parts[1])

            with client.state_lock:
                if (client.call_state != CallState.IDLE):
                    redrawMenu(client=client, notice=f"Can't place a call while {client.call_state.name}.")
                    continue

                # The target must be one of the currently online users.
                online_ids = [user.get("id") for user in client.clients]
                if (peer_id not in online_ids):
                    redrawMenu(client=client, notice=f"No online user with id {peer_id}.")
                    continue

                client.call_state = CallState.RINGING_OUT
                client.peer_id = peer_id
                try:
                    client.send_msg({"type": "client_request", "command": "call", "caller_id": client.id, "call_id": peer_id})
                except OSError as e:
                    # Roll back so the client isn't stuck ringing.
                    client.call_state = CallState.IDLE
                    client.peer_id = None
                    redrawMenu(client=client, notice=f"Unable to place call due to error: {e}")
                    continue
                redrawMenu(client=client, notice=f"Calling {peer_id}...")

        elif (command == "/accept"):
            with client.state_lock:
                if (client.call_state != CallState.RINGING_IN):
                    redrawMenu(client=client, notice="Cannot accept call. No incoming call.")
                    continue
                try:
                    client.send_msg({"type": "client_request", "command": "accept"})
                except OSError as e:
                    redrawMenu(client=client, notice=f"Unable to accept call due to error: {e}")
                    continue
                client.call_state = CallState.IN_CALL
                client.peer_id = client.pending_caller
                client.pending_caller = None
                start_media(client)
                redrawMenu(client=client, notice=f"Connected with peer {client.peer_id}")

        elif (command == "/reject"):
            with client.state_lock:
                if (client.call_state != CallState.RINGING_IN):
                    redrawMenu(client=client, notice="Cannot reject call. No incoming call.")
                    continue
                caller = client.pending_caller
                client.call_state = CallState.IDLE
                client.pending_caller = None
                try:
                    client.send_msg({"type": "client_request", "command": "reject"})
                except OSError as e:
                    redrawMenu(client=client, notice=f"Rejected call locally, but could not notify server: {e}")
                    continue
                redrawMenu(client=client, notice=f"Rejected call from {caller}.")

        elif (command == "/end"):
            with client.state_lock:
                if (client.call_state != CallState.IN_CALL):
                    redrawMenu(client=client, notice="Cannot end call. No call in progress.")
                    continue
                peer = client.peer_id
                client.call_state = CallState.IDLE
                client.peer_id = None
                stop_media(client)
                try:
                    client.send_msg({"type": "client_request", "command": "end"})
                except OSError as e:
                    redrawMenu(client=client, notice=f"Ended call locally, but could not notify server: {e}")
                    continue
                redrawMenu(client=client, notice=f"Ended call with {peer}.")

        elif (command == "/quit"):
            # Mark the quit as intentional before closing, so recvLoop
            # doesn't report it as a server disconnect.
            client.quitting.set()

            # Stop any call before closing the UDP socket it uses.
            with client.state_lock:
                stop_media(client)

            if (client.udp_sock is not None):
                client.udp_sock.close()

            try:
                client.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            client.sock.close()
            break

        else:
            redrawMenu(client, notice=f"Unknown command: {command}. Type `/help` for a list of commands.")

    # Let the receiver finish writing received_<id>.wav before exiting
    # (the media threads are daemons and would otherwise be killed).
    wait_media(client, timeout=5)

    # Shutdown: exit 0 for a user quit, 1 if the server went away
    print("Goodbye, exiting program...")
    if (client.quitting.is_set()):
        sys.exit(0)
    if (client.server_gone.is_set()):
        sys.exit(1)
