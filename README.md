# Voice Over IP - CSI 2470 Final Project
A client-server VoIP application that simulates a voice call by transferring a generated .wav file from one client to another instead of capturing live audio. Clients connect to a central server over TCP that manages call signaling (call, accept, reject, and end) and tracks each client's call state. Once a call is accepted, the audio file is split into packets and sent over UDP through the server to the other client.

## How to Run

### Requirements
- Python 3.12 or newer (the dual-stack server uses `socket.create_server`)
- No external libraries required (standard library only)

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

Start at least two clients so one can call the other. Each client connects to the server over TCP. The following should appear in each client's terminal:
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
Client ID: 49152
STATUS: IDLE
======================
|    Online Users    |
======================
| <client-1> | 49153 |
======================
> 

```

### 3. Place a call
1. On the first client, use the ```/call <client-2's ID>``` command to call the second client.
2. On the second client, ```/accept``` or ```/reject``` the call.
3. If the call is accepted, the audio file is sent over UDP through the server to the other client.
4. Either client can end the call with the ```/end``` command.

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

### 6. Stop the server
Press **Ctrl+C** in the server terminal. The server checks for the interrupt every second, so it may take up to a second to shut down.


## Frames for VoIP Signaling Protocol (TCP)
The server listens on port 5789 for new connections.

## Framing rules (both directions)
- Each message is one JSON object on one line, followed by a single \n.
- Encoding is UTF-8.
- Do not pretty-print (json.dumps(msg) with no indent=).
- Every message has a "type" field.

## Field types

| Field      | Type     | Notes |
|------------|----------|-------|
| `type`     | string   | Message type, see below |
| `status`   | string   | Result of the connection, e.g. `"successful"`. |
| `username` | string   | Username chosen by the client when registering. |
| `client_id`| integer  | The client's assigned port, ranging from 49152–65534. |
| `server_id`| integer  | The server's UDP relay port, set at 65535. |
| `clients`  | object[] | An array of registered clients, each `{"username": string, "id": integer}`. Excludes the requestor/recipient. |
| `command`  | string   | Client command that requires server data/action. |
| `exception`| string   | The error message associated with any exceptions handled/thrown. |

## Message sequence

```
Client                         Server
  |------ TCP connect ----------->|
  |<----- connect ----------------|   (1)
  |------ register -------------->|   (2)
  |<----- welcome ----------------|   (3) port assigned here
  |<----- client_list ------------|   (4) sent right after welcome
  |                               |
  |------ client_request -------->|   (5) on /refresh
  |<----- client_list ------------|   (4)
```

## Messages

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
Sent immediately after `welcome`, and again in response to each `client_request` with `"command": "refresh"`.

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
// Asks the server for a fresh list of clients
{"type": "client_request", "command": "refresh"}\n

// Places a call to another client
{"type": "client_request", "command": "call", "caller_id": <id>, "call_id": <id>}\n

// Accepts a call from another client
{"type": "client_request", "command": "accept"}\n

// Rejects a call from another client
{"type": "client_request", "command": "reject"}\n

// Ends a call between two clients
{"type": "client_request", "command": "end"}\n

// Disconnects the client from the server and ends the program safely.
{"type": "client_request", "command": "quit"}\n
```

### 6. Server Call Management (Server -> Client)
Sent by the server to a client when it needs input from a client to handle calls.

```
// Notifies the client they are receiving a call
{"type": "call_mgmt", "handle": "call", "caller_id": <id>}\n

// Notifies the client their call was accepted
{"type": "call_mgmt", "handle": "accept_call"}\n

// Notifies the client their call was rejected
{"type": "call_mgmt", "handle": "reject_call"}\n

// Notifies the client their call has ended
{"type": "call_mgmt", "handle": "end_call"}\n
```

### 7. Error (Server -> Client)
Sent by the server whenever a message received from the client results in an error.
Errors include:
    - duplicate names
    - malformed JSON
    - timeouts
    - full port range

```
{"type" : "error", "exception":"<error_message>"}\n
```
This is for debugging purposes.

## Media frames (UDP)
Audio travels over UDP, separately from the TCP signaling above.

- Each client binds a UDP socket to its `client_id` port.
- Clients send media only to the server's relay at `(server host, server_id)`, never directly to each other.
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

- The whole datagram (header + audio) is at most **1400 bytes**, so a chunk holds `(1400 - 12) // (sampwidth * nchannels)` frames. For `tone.wav` (48 kHz, stereo, 16-bit) that is 347 frames (1388 bytes, about 7.2 ms).
- Senders pace packets at real-time speed (one chunk every `frames / framerate` seconds).
- Every client sends `tone.wav`, so both sides agree on the audio format without negotiating it.
