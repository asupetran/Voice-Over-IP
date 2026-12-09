# Voice Over IP - CSI 2470 Final Project
A client-server VoIP application that simulates a voice call by transferring a generated .wav file from one client to another instead of capturing live audio. Clients connect to a central server over TCP that manages call signaling (call, accept, reject, and end) and tracks each client's call state. Once a call is accepted, the audio file is split into packets and sent over UDP through the server to the other client.

## How to Run

### Requirements
- Python 3.12 or newer (`client.py` uses f-strings that reuse the same quote type inside `{}`, which older versions reject as a syntax error)
- No external libraries required (standard library only)
- `tone.wav` in the project folder. To regenerate it, run `python make_tone.py` (20 s, 44.1 kHz, 16-bit mono).

### 1. Start the server
Open a terminal in the project folder and run:

```
python server.py
```

On macOS, you may need to use `python3` instead of `python`. You should see this message in the terminal:
```
Server listening on port 5789 (IPv4 + IPv6). Press Ctrl+C to stop.
```

### 2. Connect the clients
Open a separate terminal for each client and run:

```
python client.py
```

Optional flags:

| Flag | Default | Effect |
|------|---------|--------|
| `--drop-every N` | `0` (off) | Skips sending every Nth audio packet to simulate packet loss. |
| `--wav NAME` | `tone.wav` | WAV file to stream during calls, relative to the folder `client.py` is in. |

Start at least two clients so one can call the other. Each client asks for a username (up to 10 characters), then connects to the server over TCP. The following should appear in each client's terminal:
```
Welcome, <client-1>
Client ID: 49152
STATUS: IDLE
======================
|    Online Users    |
======================
| <client-2> | 49153 |
======================
>

```
```
Welcome, <client-2>
Client ID: 49153
STATUS: IDLE
======================
|    Online Users    |
======================
| <client-1> | 49152 |
======================
>

```

### 3. Place a call
1. On the first client, use the ```/call <client-2's ID>``` command to call the second client.
2. On the second client, ```/accept``` or ```/reject``` the call.
3. If the call is accepted, both clients stream their audio file over UDP through the server to the other client.
4. Either client can end the call with the ```/end``` command.
5. When the call ends, each client saves what it received as `received_<client ID>.wav` and prints a summary of packets sent, received, missing, duplicated and out of order, plus the average and maximum one-way delay.

### 4. Obtain a list of commands
To obtain a list of commands, use ```/help```. This is the expected result:
```
List of client commands:

- /help       :  displays this list of client commands

- /refresh    :  refreshes the list of online clients on the main menu

- /call <id>  :  places a call to the client with the specified id

- /accept     :  accepts an incoming call

- /reject     :  rejects an incoming call

- /end        :  ends an ongoing call

- /quit       :  disconnects the client from the server and exits the program

Entering anything not on this list into the client command prompt will result in an unknown command error.
```


### 5. Test the connection (optional)
To check that the server is reachable without running a client, use:

```
nc localhost 5789
```

The server should reply with `{"type": "connect", "status": "successful"}`.

### 6. Stop the server
Press **Ctrl+C** in the server terminal. The server checks for the interrupt every second, so it may take up to a second to shut down. Connected clients will show `Server disconnected. Press Enter to exit.`
Alternatively, the clients shutdown their sockets and display a call summary if the client was in a call when the server died.


## Frames for VoIP Signaling Protocol (TCP)
The server listens on port 5789 for new connections.

### Framing rules (both directions)
- Each message is one JSON object on one line, followed by a single `\n`.
- Encoding is UTF-8.
- Do not pretty-print (`json.dumps(msg)` with no `indent=`).
- Every message has a `"type"` field.

### Field types

| Field      | Type     | Notes |
|------------|----------|-------|
| `type`     | string   | Message type, see below. |
| `status`   | string   | Result of the connection, e.g. `"successful"`. |
| `username` | string   | Username chosen by the client when registering. Must be unique on the server. |
| `client_id`| integer  | The client's assigned port. The protocol allows 49152–65534; the current server hands out 49152–49160 (see [Current Limitations](#current-limitations)). |
| `server_id`| integer  | The server's UDP relay port, set at 65535. |
| `clients`  | object[] | An array of registered clients, each `{"username": string, "id": integer}`. Excludes the requestor/recipient. |
| `command`  | string   | Client command that requires server data/action. |
| `caller_id`| integer  | ID of the client placing a call. |
| `call_id`  | integer  | ID of the client being called. |
| `handle`   | string   | Call event the server is reporting: `call`, `accept_call`, `reject_call` or `end_call`. |
| `exception`| string   | The error message associated with any exceptions handled/thrown. |

### Message sequence

A basic message sequence between the server and two clients goes as follows (the numbers refer to [Message Frames](#message-frames)):
```
Client A                          Server                          Client B
   |                                 |   (B is already registered)    |
   |------ TCP connect ------------->|                                |
   |<----- connect ------------------|                                |  (1)
   |------ register ---------------->|                                |  (2)
   |<----- welcome ------------------|                                |  (3) port assigned here
   |<----- client_list --------------|------ client_list ------------>|  (4) A gets its list right after
   |                                 |                                |      welcome; B gets a broadcast
   |                                 |                                |      saying A is online
   |------ client_request:refresh -->|                                |  (5a) on /refresh
   |<----- client_list --------------|                                |  (4)
   |                                 |                                |
   |------ client_request:call ----->|------ call_mgmt:call --------->|  (5b) -> (6a) on /call from A
   |<----- call_mgmt:accept_call ----|<----- client_request:accept ---|  (5c) -> (6b) on /accept from B
   |                                 |                                |
   |====== UDP media ===============>|====== UDP media ==============>|  relayed A -> B
   |<===== UDP media ================|<===== UDP media ===============|  relayed B -> A
   |                                 |                                |
   |------ client_request:end ------>|------ call_mgmt:end_call ----->|  (5e) -> (6d) on /end from A
```

If B runs `/reject` instead, B sends (5d) and the server forwards `call_mgmt:reject_call` (6c) to A.

When a client disconnects for any reason, the server ends that client's call (sending `end_call`, or `reject_call` if the client was still ringing) to its partner, frees its port, and broadcasts a new `client_list` to everyone else.

## Socket Calls

Following the message sequence, these are the socket calls made in each phase. Line numbers refer to the current version of each file.

| Phase | Client ([client.py](client.py)) | Server ([server.py](server.py)) |
|-------|-----------------------|-----------------------|
| Server startup (TCP) | — | `socket.create_server((HOST, 5789), family=AF_INET6, dualstack_ipv6=True, backlog=9)` creates, binds and listens in one call ([L305](server.py#L305)); `soc.settimeout(1.0)` so Ctrl+C is noticed ([L329](server.py#L329)) |
| Server startup (UDP relay) | — | `socket.socket(AF_INET6, SOCK_DGRAM)` ([L314](server.py#L314)); `setsockopt(IPPROTO_IPV6, IPV6_V6ONLY, 0)` to also accept IPv4 ([L315](server.py#L315)); `bind((HOST, 65535))` ([L316](server.py#L316)); relay thread started ([L325](server.py#L325)) |
| TCP connect | `socket.create_connection(("127.0.0.1", 5789), timeout=5)` ([L787](client.py#L787)); `settimeout(None)` to go back to blocking ([L792](client.py#L792)) | `soc.accept()` ([L336](server.py#L336)); new `handle_client` thread per connection ([L342](server.py#L342)); `conn.makefile("r")` for line reads ([L221](server.py#L221)) |
| (1) connect | `recv(4096)` until a `\n` arrives ([L261](client.py#L261), called at [L803](client.py#L803)) | `conn.sendall(...)` ([L25](server.py#L25), called at [L224](server.py#L224)) |
| (2) register | `sendall(...)` ([L242](client.py#L242), called at [L809](client.py#L809)) | `reader.readline()` ([L227](server.py#L227)) |
| (3) welcome | `recv(4096)` ([L812](client.py#L812)) | `sendall(...)` ([L256](server.py#L256)) |
| (4) client_list | `recv(4096)` in the `recvLoop` background thread ([L679](client.py#L679)) | `broadcast_client_list()` → `sendall(...)` to every client ([L68](server.py#L68)) |
| UDP setup | `socket.socket(AF_INET, SOCK_DGRAM)` ([L835](client.py#L835)); `bind(("127.0.0.1", client_id))` ([L837](client.py#L837)) | — |
| (5a) refresh | `sendall(...)` ([L870](client.py#L870)), reply read by `recvLoop` | `for line in reader` ([L260](server.py#L260)); `sendall(client_list)` ([L263](server.py#L263)) |
| (5b) call → (6a) | Caller: `sendall(...)` ([L894](client.py#L894)). Callee: `recv` in `recvLoop` | `readline` ([L260](server.py#L260)); `sendall` to callee via `send_outgoing` ([L79](server.py#L79), called at [L271](server.py#L271)) |
| (5c/5d) accept / reject → (6b/6c) | Callee: `sendall(...)` ([L909](client.py#L909) / [L928](client.py#L928)). Caller: `recv` in `recvLoop` | `readline`; `sendall` to caller ([L271](server.py#L271)) |
| Media send | `sendto(header + audio, ("127.0.0.1", 65535))` paced at real time ([L503](client.py#L503)) | `recvfrom(65535)` ([L195](server.py#L195)); `sendto(data, (peer_ip, peer_id))` ([L210](server.py#L210)) |
| Media receive | `select.select` + `recvfrom` to drain stale datagrams ([L534-535](client.py#L534-L535)); `settimeout(0.5)` ([L583](client.py#L583)); `recvfrom(2048)` ([L589](client.py#L589)) | — |
| (5e) end → (6d) | Ender: `sendall(...)` ([L944](client.py#L944)). Partner: `recv` in `recvLoop` | `readline`; `sendall` to partner ([L271](server.py#L271)) |
| /quit | `udp_sock.close()` ([L960](client.py#L960)); `sock.shutdown(SHUT_RDWR)` ([L963](client.py#L963)); `sock.close()` ([L966](client.py#L966)) | `readline` returns EOF, loop ends; `send_outgoing` (end partner's call) and `broadcast_client_list()` ([L296-297](server.py#L296-L297)); `conn.close()` ([L298](server.py#L298)) |
| Server shutdown | `recv` returns `b''` and the client reports the disconnect ([L266](client.py#L266)) | `soc.close()` ([L346](server.py#L346)); `udp_soc.close()`, which makes the relay's `recvfrom` raise and end its thread ([L347](server.py#L347)) |

## Message Frames

### 1. Connect (Server → Client)
Sent once, right after the TCP connection is accepted. It confirms that the client has reached a server that speaks this protocol. The client must not send `register` before receiving this.

```
{"type": "connect", "status": "successful"}\n
```

### 2. Register (Client → Server)
Sent once by the client after receiving `connect`. Registers a username with the server.

```
{"type": "register", "username": "<user>"}\n
```

### 3. Welcome (Server → Client)
Sent in response to `register`, after the server has assigned the client a port. `client_id` is the assigned port.

```
{"type": "welcome", "client_id": <client_id>, "server_id": <server_id>}\n
```

### 4. Client List (Server → Client)
Sent immediately after `welcome`, again in response to each `client_request` with `"command": "refresh"`, and broadcast to every client whenever a client registers or disconnects.

The list contains only **registered** clients. It **excludes the client that receives it**.
For example, the list sent to client `49156` will not contain `49156`.

```
{"type": "client_list", "clients": [{"username": "<user1>", "id": <client_id>}, {"username": "<user2>", "id": <client_id>},...]}\n
```

An empty list is valid:

```
{"type": "client_list", "clients": []}\n
```

### 5. Client Request (Client → Server)
Sent by the client when a command needs data from the server.
Available commands:

```
// (a) Asks the server for a fresh list of clients
{"type": "client_request", "command": "refresh"}\n

// (b) Places a call to another client
{"type": "client_request", "command": "call", "caller_id": <id>, "call_id": <id>}\n

// (c) Accepts a call from another client
{"type": "client_request", "command": "accept"}\n

// (d) Rejects a call from another client
{"type": "client_request", "command": "reject"}\n

// (e) Ends a call between two clients
{"type": "client_request", "command": "end"}\n

// (f) Disconnects the client from the server and ends the program safely.
{"type": "client_request", "command": "quit"}\n
```

Notes:
- For (b), the server takes the caller's ID from its own records, not from `caller_id`.
- (e) also cancels an outgoing call that has not been answered yet.
- The server supports (f), but the current client does not send it. On `/quit` the client closes its socket instead, and the server handles that the same way.
- The server ignores any other `command` value.

### 6. Server Call Management (Server → Client)
Sent by the server to tell a client about a change in its call.

```
// (a) Notifies the client they are receiving a call
{"type": "call_mgmt", "handle": "call", "caller_id": <id>}\n

// (b) Notifies the client their call was accepted
{"type": "call_mgmt", "handle": "accept_call"}\n

// (c) Notifies the client their call was rejected
{"type": "call_mgmt", "handle": "reject_call"}\n

// (d) Notifies the client their call has ended
{"type": "call_mgmt", "handle": "end_call"}\n
```

### 7. Error (Server → Client)
Sent by the server whenever a message received from the client results in an error.

```
{"type": "error", "exception": "<error_message>"}\n
```

Possible `exception` values:

| When | `exception` | Connection afterwards |
|------|-------------|-----------------------|
| Registering | `expected register`, `duplicate name`, `port range full` | Closed |
| Any message | `malformed JSON` | Closed |
| `call` | `no such client`, `cannot call yourself`, `you are already in a call`, `client is busy` | Stays open |
| `accept` / `reject` | `no incoming call`, `caller is no longer connected` | Stays open |
| `end` | `not in a call` | Stays open |

The client shows these as `Server error: <message>`.

## Media frames (UDP)
Audio travels over UDP, separately from the TCP signaling above.

- Each client binds a UDP socket to its `client_id` port.
- Clients send media only to the server's relay at `(server host, server_id)`, never directly to each other.
- The relay identifies the sender by its source IP and port, which must match a registered client's IP and `client_id`.
- The relay forwards each datagram **unchanged** to the sender's call partner. It does not read or rewrite the header.
- The relay only forwards while the sender is `IN_CALL`. Datagrams from a client that is not in a call are dropped.
- A receiver ignores any datagram that did not come from the relay address or is shorter than the header.

### Datagram layout
A 12-byte header in network byte order (big-endian), followed by the audio bytes:

```
 0                   1                   2                   3
 0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
|                     sequence number (uint32)                  |
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
|                                                               |
+                    send time in ms (uint64)                   +
|                                                               |
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
|                  audio bytes (raw PCM frames) ...             |
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
```

| Field        | Type     | Bytes | Notes |
|--------------|----------|-------|-------|
| `seq`        | `uint32` | 0–3   | Starts at 0 for every call, +1 per chunk. A sequence number skipped by `--drop-every` is never sent, which leaves a gap. |
| `send_ms`    | `uint64` | 4–11  | Sender's wall-clock time in milliseconds when the packet was sent (Unix epoch). The receiver uses it for one-way delay. |
| audio        | bytes    | 12–   | Whole PCM frames from the WAV file, in the file's own format. |

In Python: `struct.pack("!IQ", seq, send_ms) + audio`.

- The whole datagram (header + audio) is at most **1400 bytes**, so a chunk holds `(1400 - 12) // (sampwidth * nchannels)` frames. For `tone.wav` (44.1 kHz, mono, 16-bit) that is 694 frames (1388 bytes, about 15.7 ms).
- Senders pace packets at real-time speed (one chunk every `frames / framerate` seconds).
- Every client sends `tone.wav`, so both sides agree on the audio format without negotiating it.
- The receiver writes chunks to `received_<client_id>.wav` in sequence order and fills each missing chunk with silence.

## Current Limitations

**Network and deployment**
- **Single machine only.** The client's server address is hard-coded as `SERVER_HOST = "127.0.0.1"` ([client.py:70](client.py#L70)), and the client binds its UDP socket to `127.0.0.1`. To run across machines, the server address would need to become a command-line option and the UDP socket would need to bind to `""`.
- **The client uses IPv4 only.** The server accepts IPv4 and IPv6, but the client always connects and sends over IPv4.
- **No NAT traversal.** The relay sends to `(client IP, client_id)`, so each client must be reachable at the same port it was assigned. That works on localhost or a LAN, but not behind NAT.
- **At most 9 clients at once.** The server hands out ports 49152–49160 (`PORT_MAX` in [server.py:12](server.py#L12)). The 10th client gets `port range full`. The relay port (65535) is fixed, and the server will not start if it is in use.

**Audio**
- **No live audio.** Both sides stream a WAV file instead of a microphone, and the received audio is saved to a file rather than played back during the call.
- **No format negotiation.** The receiver assumes its partner sends audio in the same format as its own `--wav` file. If two clients use files with different formats, the saved recording will be garbled.
- **No jitter buffer or retransmission.** Packets are stored by sequence number and gaps are filled with silence. Losses after the highest sequence number received (at the end of the stream) are not counted as missing.
- **Delay depends on matching clocks.** One-way delay compares the sender's and receiver's wall clocks, so it is only accurate when both run on the same machine or have synchronized clocks.
- **The call does not end when the file runs out.** After the file is sent the call stays `IN_CALL` until someone runs `/end`.

**Protocol and robustness**
- **No timeouts.** A call that is never answered rings forever, and a TCP connection that never sends `register` keeps its server thread waiting forever.
- **One bad line ends the session.** A malformed JSON line closes the connection instead of being skipped. A `register` message without a `username` field closes the connection without an error message.
- **Usernames are only limited by the client.** The 10-character limit is enforced by the client, not the server.
- **No security.** Signaling and audio are sent in plain text, with no authentication. The relay only checks a datagram's source IP and port, which another process on the same host could spoof.
- **One thread per client.** The server starts a thread for every connection, which is fine for this class project but would not scale to many users.

**User interface**
- **The menu redraw can hide typed text.** The client clears and redraws the whole screen whenever a message arrives (for example a `client_list` broadcast), which can hide text the user was partway through typing. The typed text is still submitted when Enter is pressed.

## Contributions
|                                                   |                                |
|---------------------------------------------------|--------------------------------|
| **Client ([client.py](client.py))**               | Developed by Jay M.            |
| **Server ([server.py](server.py))**               | Developed by Angel S.          |
| **Tone Generator ([make_tone.py](make_tone.py))** | Developed by Jay M.            |
| **Client and Server Message Frames**              | Designed by Jay M. and Angel S.|
| **README (this document)**                        | Written by Angel S. and Jay M. |
| **M1, M2, and Final Reports**                     | Written by Angel S. and Jay M. |

This project was assisted by Anthropic's Claude AI to review: code, documentation, and debugging.
