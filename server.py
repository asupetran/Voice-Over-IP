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
    for target_conn, out_msg in outgoing:
        try:
            send_msg(target_conn, out_msg)
        except OSError:
            pass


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
        if error:
            send_error(conn, error)
            return
        
        # The registration worked, welcome them and tell everyone the list changed.
        print(f'Registered {username} as {client_id}' )
        send_msg(conn, {"type": "welcome", "client_id": client_id})
        broadcast_client_list()

        # Now keep listening for messages from this client.
        for line in reader:     # Loops until the client disconnects
            msg = json.loads(line)
            if msg.get("type") == "client_request" and msg.get("command") == "refresh":
                send_msg(conn, {"type": "client_list", "clients": build_client_list(client_id)})
                # Send them a fresh list of who is online if requested.

    except json.JSONDecodeError:
        """
        The has client sent text that isn't valid JSON.

        Try to tell them, but ignore it if the connection is already dead.
        """
        try:
            send_error(conn, "malformed JSON")
        except OSError:
            pass
    except (ConnectionError, json.JSONDecodeError):
        pass    # The connection broke
    finally:
        # Remove them from the list (which frees their port),
        # Tell everyone else that they've disconnected, and close the connection.
        if client_id is not None:
            with clients_lock:
                clients.pop(client_id, None) # Releases the port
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

print(f'Server listening on port {PORT} (IPv4 + IPv6). Press Ctrl+C to stop.')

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
