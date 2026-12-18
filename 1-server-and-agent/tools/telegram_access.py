"""Temporary name mapping for the Boost workshop. No third-party packages."""
import argparse
import base64
import codecs
import contextlib
import http.client
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import subprocess
import sys


HOST = "my.telegram.org"
IP = "149.154.167.220"
URL = f"https://{HOST}/auth"
TAG = b"# boost-ws1-my-telegram "
MAP = IP.encode() + b" " + HOST.encode() + b" " + TAG + b"temporary"
SAVED = TAG + b"previous "
ALIAS = re.compile(rb"(?i)(?<!\S)my\.telegram\.org\.?(?!\S)")


def without_alias(line):
    body, sep, comment = line.partition(b"#")
    parts = body.split(None, 1)
    if len(parts) != 2 or not ALIAS.search(parts[1]):
        return line
    cleaned = ALIAS.sub(b"", body)
    return (cleaned if len(cleaned.split()) > 1 else b"") + sep + comment


def mapping(data, undo):
    if b"\0" in data:
        raise ValueError("Unsupported hosts encoding. File left intact.")
    bom = codecs.BOM_UTF8 if data.startswith(codecs.BOM_UTF8) else b""
    data = data[len(bom):]
    lines = data.splitlines(keepends=True)
    nl = b"\r\n" if b"\r\n" in data or (not data and os.name == "nt") else b"\n"
    own = sum(line.rstrip(b"\r\n") == MAP for line in lines)
    if own > 1 or (TAG in data and not own):
        raise ValueError("Workshop markers changed. File left intact.")
    if undo and not own:
        return bom + data
    if not undo:
        if own:
            return bom + data
        addresses = set()
        for line in lines:
            fields = line.partition(b"#")[0].split()
            if len(fields) > 1 and any(ALIAS.fullmatch(v) for v in fields[1:]):
                addresses.add(fields[0])
        if addresses == {IP.encode()}:
            return bom + data  # The owner already had the correct entry.
    result = [] if undo else [MAP + nl]
    i = 0
    while i < len(lines):
        line = lines[i]
        body = line.rstrip(b"\r\n")
        if undo and body == MAP:
            pass
        elif undo and body.startswith(SAVED):
            original = base64.b64decode(body[len(SAVED):], validate=True)
            changed = without_alias(original.rstrip(b"\r\n")) + original[len(original.rstrip(b"\r\n")):]
            # A blank line without a final newline produces no splitlines entry.
            if changed:
                if lines[i+1:i+2] != [changed]:
                    raise ValueError("Another app edited a shared entry. File left intact.")
                i += 1
            result.append(original)
        elif not undo and without_alias(body) != body:
            result.extend([SAVED + base64.b64encode(line) + nl, without_alias(body) + line[len(body):]])
        else:
            result.append(line)
        i += 1
    return bom + b"".join(result)


def form(pinned, expected_ip=None):
    conn = http.client.HTTPSConnection(HOST, timeout=9, context=ssl.create_default_context())
    if pinned:
        connect = conn._create_connection
        conn._create_connection = lambda addr, *a, **kw: connect((IP, addr[1]), *a, **kw)
    try:
        conn.request("GET", "/auth")
        peer = conn.sock.getpeername()[0] if conn.sock else "unknown"
        response = conn.getresponse()
        found = re.search(rb"<input\b[^>]*(?:phone|type=[\"']tel)", response.read(500000), re.I)
        print(f"{'Pinned' if pinned else 'Normal'}: peer {peer}, HTTP {response.status}, phone field {bool(found)}", flush=True)
        return response.status == 200 and bool(found) and (not expected_ip or peer == expected_ip) and (not pinned or peer == IP)
    except (OSError, http.client.HTTPException) as e:
        print(f"{'Pinned' if pinned else 'Normal'}: {e}", flush=True)
        return False
    finally:
        conn.close()


def change(path, undo):
    with path.open("r+b", buffering=0) as f:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        before = f.read()
        after = mapping(before, undo)
        if before == after:
            return False
        try:
            f.seek(0)
            if f.write(after) != len(after):
                raise OSError("Incomplete write")
            f.truncate()
            os.fsync(f.fileno())
        except OSError:
            f.seek(0)
            f.write(before)
            f.truncate()
            os.fsync(f.fileno())
            raise
    return True


def flush():
    if os.name == "nt":
        programs = [[str(Path(os.environ["SystemRoot"]) / "System32/ipconfig.exe"), "/flushdns"]]
    elif sys.platform == "darwin":
        programs = [["/usr/bin/dscacheutil", "-flushcache"], ["/usr/bin/killall", "-HUP", "mDNSResponder"]]
    else:
        programs = [[shutil.which("resolvectl"), "flush-caches"]] if shutil.which("resolvectl") else []
    for args in programs:
        with contextlib.suppress(OSError):
            subprocess.run(args, check=False, stdout=subprocess.DEVNULL)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["check", "apply", "undo"])
    action = parser.parse_args().action
    path = Path(os.environ["SystemRoot"]) / "System32/drivers/etc/hosts" if os.name == "nt" else Path("/etc/hosts")
    if action == "undo":
        if TAG not in path.read_bytes():
            print("No workshop change to undo.")
            return 0
        change(path, True)
        flush()
        print("Workshop mapping removed; previous entries preserved.")
        return 0
    if action == "check":
        normal = form(False)
        pinned = form(True)
        return 0 if normal else (2 if pinned else 3)
    if not form(True):
        raise ValueError("Candidate did not pass the HTTPS form check. No change.")
    changed = change(path, False)
    try:
        flush()
        if IP not in {item[4][0] for item in socket.getaddrinfo(HOST, 443)} or not form(False, expected_ip=IP):
            raise ValueError("Normal HTTPS verification failed.")
    except Exception:
        if changed:
            change(path, True)
            flush()
            print("Workshop change reverted.")
        raise
    print("READY. Open " + URL + " in the student's usual browser. After sign-in run undo.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError) as error:
        sys.exit(str(error))
