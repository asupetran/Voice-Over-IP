import json
import socket
import sys
import threading

HOST = ''    # '' = listen on all interfaces
PORT = 5789     # Server port
UDP_PORT = 65535    # Port of the UDP relay. Sent to clients as "server_id" in the welcome message


PORT_MIN = 49152
PORT_MAX = 49160    # The range for the client ports, will be used for allocation

# Registry of connected clients, keyed by the port number assigned to each one.
# The assigned port doubles as the client's unique ID.
clients = {}    # client_id -> {"username": ..., "conn": ...}
clients_lock = threading.Lock()     # Threads share `clients`, so protect it

def send_msg(conn, msg):
    """
    Turns the message into JSON text and sends it
    
    The new line tells the other side "this message is finished".
    """
    conn.sendall((json.dumps(msg) + "\n").encode())

def build_client_list(my_id):
    """
    Makes a list of everyone online EXCEPT the person asking.

    Lock access to the clients' dictionary first so no one changes the list while we read it.
    """
    with clients_lock:
        return [{"username": c["username"], "id": cid}
                for cid, c in clients.items() if cid != my_id]

def allocate_port():
    """
    Call this while holding clients_lock.

    Finds the first port number in our range that nobody is using yet.

    Returns None if every port is taken.
    """
    for p in range(PORT_MIN, PORT_MAX + 1):
        if p not in clients:
            return p
    return None

def send_error(conn, message):
    """
    Tells the client that something went wrong.
    """
    send_msg(conn, {"type": "error", "exception": message})

def broadcast_client_list():
    """
    Sends everyone an updated list of who is online.

    The list is sent whenever someone joins or leaves.

    Copy the list first, so we aren't holding the lock while sending (because sending can be slow).
    """
    with clients_lock:
        snapshot = list(clients.items())
    for cid, c in snapshot:
        try:
            send_msg(c["conn"], {"type": "client_list", "clients": build_client_list(cid)})
        except OSError:
            pass    # That client is disconnecting; its own thread will clean up

# ----- Call control -----
def send_outgoing(outgoing):
    """
    Sends a list of (connection, message) pairs.
    """
    for target_conn, out_msg in outgoing:
        try:
            send_msg(target_conn, out_msg)
        except OSError:
            pass

def reset_call(client):
    """
    Puts a client back to "not in a call".

    Call this while holding clients_lock.
    """
    client["state"] = "idle"
    client["peer"] = None

def leave_call(client_id):
    """
    Ends the call for a client who is disconnecting.
    """
    me = clients.get(client_id)
    if me is None or me["peer"] is None:
        return []
    other = clients.get(me["peer"])
    if other is None:
        return []
    handle = "reject_call" if me["state"] == "ringing" else "end_call"
    reset_call(other)
    return [(other["conn"], {"type": "call_mgmt", "handle": handle})]

def handle_call_request(my_id, command, msg):
    """
    Handles the call commands: "call", "accept", "reject" and "end".

    Each client is always in one of these states:
        idle    - not in a call
        calling - placed a call and is waiting for an answer
        ringing - is being called and has not answered yet
        in_call - the call was accepted

    All the checking and changing happens while holding the lock, so two clients
    can't, for instance, call the same person at the same moment.

    Returns (error, outgoing):
        error    - an error string if the request was not allowed, otherwise None
        outgoing - a list of (connection, message) pairs to send after the lock is released
    """
    error = None
    outgoing = []

    with clients_lock:
        me = clients.get(my_id)
        if me is None:
            return "not registered", []

        if command == "call":
            target_id = msg.get("call_id")
            target = clients.get(target_id) if isinstance(target_id, int) else None

            if target is None:
                error = "no such client"
            elif target_id == my_id:
                error = "cannot call yourself"
            elif me["state"] != "idle":
                error = "you are already in a call"
            elif target["state"] != "idle":
                error = "client is busy"
            else:
                # Link the two clients together and tell the target they have a call.
                # The caller's ID comes from our own records, not from the message.
                me["state"] = "calling"
                me["peer"] = target_id
                target["state"] = "ringing"
                target["peer"] = my_id
                outgoing.append((target["conn"], {"type": "call_mgmt", "handle": "call", "caller_id": my_id}))

        elif command in ("accept", "reject"):
            # Only the person being called can accept or reject
            if me["state"] != "ringing":
                error = "no incoming call"
            else:
                caller = clients.get(me["peer"])
                if caller is None:
                    # The caller disconnected before we answered
                    reset_call(me)
                    error = "caller is no longer connected"
                elif command == "accept":
                    me["state"] = "in_call"
                    caller["state"] = "in_call"
                    handle = "accept_call"
                else:
                    reset_call(me)
                    reset_call(caller)
                    handle = "reject_call"
                if caller is not None:
                    outgoing.append((caller["conn"], {"type": "call_mgmt", "handle": handle}))

        elif command == "end":
            # Either person can end a call. The caller can also use this to
            # cancel a call that hasn't been answered yet.
            if me["state"] not in ("calling", "in_call"):
                error = "not in a call"
            else:
                other = clients.get(me["peer"])
                reset_call(me)
                if other is not None:   # The other person may have already disconnected
                    reset_call(other)
                    outgoing.append((other["conn"], {"type": "call_mgmt", "handle": "end_call"}))

    return error, outgoing

# ----- UDP routing -----

def udp_relay(udp_soc):
    """
    Passes audio data between two clients who are in a call.
    """
    while True:
        try:
            data, addr = udp_soc.recvfrom(65535)
        except OSError:
            return  # The socket was closed, so the server is shutting down

        with clients_lock:
            sender = clients.get(addr[1])
            if sender is None or sender["ip"] != addr[0] or sender["state"] != "in_call":
                continue
            peer_id = sender["peer"]
            peer = clients.get(peer_id)
            if peer is None:
                continue
            destination = (peer["ip"], peer_id)

        try:
            udp_soc.sendto(data, destination)
        except OSError:
            pass    # Couldn't deliver this packet; UDP doesn't guarantee delivery anyway

def handle_client(conn, address):
    """
    This runs in its own thread, one for each connected client.

    It handles everything for that one client from start to finish.
    """
    client_id = None # There is no ID yet; a client receives one after registering
    reader = conn.makefile("r") # Lets us read one line at a time
    try:
        # The server sends the client a message stating the connection was successful
        send_msg(conn, {"type": "connect", "status": "successful"})

        # The first thing the client must send is a "register" message.
        line = reader.readline()
        if not line:
            return  # The Client left
        msg = json.loads(line)
        if msg.get("type") != "register":
            send_error(conn, "expected register")
            return
        
        # Check that the username is not taken, then give them a port/ID.
        # This all happens under the lock so two clients can't grab the same name or port at the same time.
        username = msg["username"]
        with clients_lock:
            if any(c["username"] == username for c in clients.values()):
                error = "duplicate name"
            else:
                client_id = allocate_port()
                error = "port range full" if client_id is None else None
                if client_id is not None:
                    clients[client_id] = {"username": username, "conn": conn}
                    clients[client_id]["ip"] = address[0]   # Used to route UDP packets
                    clients[client_id]["state"] = "idle"    # idle / calling / ringing / in_call
                    clients[client_id]["peer"] = None       # ID of the other person in the call
        if error:
            send_error(conn, error)
            return
        
        # The registration worked, welcome them and tell everyone the list changed.
        print(f'Registered {username} as {client_id}' )
        # send_msg(conn, {"type": "welcome", "client_id": client_id})
        send_msg(conn, {"type": "welcome", "client_id": client_id, "server_id": UDP_PORT})
        broadcast_client_list()

        # Now keep listening for messages from this client.
        for line in reader:     # Loops until the client disconnects
            msg = json.loads(line)
            if msg.get("type") == "client_request" and msg.get("command") == "refresh":
                send_msg(conn, {"type": "client_list", "clients": build_client_list(client_id)})
                # Send them a fresh list of who is online if requested.

            # Call commands. Errors go back to this client, and the call messages go to the other client.
            elif msg.get("type") == "client_request" and msg.get("command") in ("call", "accept", "reject", "end"):
                call_error, outgoing = handle_call_request(client_id, msg.get("command"), msg)
                if call_error:
                    send_error(conn, call_error)
                send_outgoing(outgoing)

            # The client asks to disconnect; leave the loop and the `finally` cleans up.
            elif msg.get("type") == "client_request" and msg.get("command") == "quit":
                break

    except json.JSONDecodeError:
        """
        The has client sent text that isn't valid JSON.

        Try to tell them, but ignore it if the connection is already dead.
        """
        try:
            send_error(conn, "malformed JSON")
        except OSError:
            pass
    except ConnectionError:
        pass    # The connection broke
    finally:
        # Remove them from the list (which frees their port),
        # Tell everyone else that they've disconnected, and close the connection.
        if client_id is not None:
            with clients_lock:
                outgoing = leave_call(client_id)    # NEW: end their call, if they were in one
                clients.pop(client_id, None) # Releases the port
            send_outgoing(outgoing)     # NEW: tell the other person the call is over
            broadcast_client_list()
        conn.close()
        print(f'Disconnected {address[0]}:{address[1]}')


# ----- Start the Server -----
try:
    # Dual-stack socket: accepts both IPv4 (127.0.0.1) and IPv6 (::1) clients
    soc = socket.create_server((HOST, PORT), family=socket.AF_INET6,
                               dualstack_ipv6=True, backlog=9)
except OSError as e:
    print(f'Bind failed. Error Code: {e.errno} Message: {e.strerror}')
    sys.exit(1)

# UDP socket for audio data, on UDP_PORT (the "server_id" clients send their audio to).
# Also dual-stack so IPv4 and IPv6 clients both work.
try:
    udp_soc = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
    udp_soc.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
    udp_soc.bind((HOST, UDP_PORT))
except OSError as e:
    print(f'UDP bind failed. Error Code: {e.errno} Message: {e.strerror}')
    soc.close()
    sys.exit(1)

print(f'Server listening on port {PORT} (IPv4 + IPv6). Press Ctrl+C to stop.')

# Starts the thread that passes audio packets between clients
threading.Thread(target=udp_relay, args=(udp_soc,), daemon=True).start()

# Wakeup once a second to allow KeyboardInterrupt
# (Otherwise, the server would wait forever for a client and Ctrl+C would not work)
soc.settimeout(1.0)

# Keep server running until KeyboardInterrupt
try:
    while True:
        try:
            # Wait for a new client to connect.
            conn, address = soc.accept()
        except TimeoutError:
            continue    # Nobody connected this second, so check again
        print(f'Connected with {address[0]}:{address[1]}')
        # Start a new thread so this client is handled on its own,
        # and the server can keep accepting other clients.
        threading.Thread(target=handle_client, args=(conn, address), daemon=True).start()
except KeyboardInterrupt:
    print('\nShutting down server')
finally:
    soc.close() # Always closes the server socket when the server shuts down
    udp_soc.close() # Closes the UDP socket, which stops the relay thread