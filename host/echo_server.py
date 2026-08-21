#!/usr/bin/env python3
"""Trivial TCP echo server for the n64net end-to-end test.

The N64 connects to this through bridge.py and expects its bytes back verbatim.
"""

import argparse
import socketserver


class Echo(socketserver.BaseRequestHandler):
    def handle(self):
        peer = f"{self.client_address[0]}:{self.client_address[1]}"
        print(f"[echo] open  {peer}", flush=True)
        try:
            while True:
                data = self.request.recv(4096)
                if not data:
                    break
                print(f"[echo] {len(data):4d} B  {data[:60]!r}", flush=True)
                self.request.sendall(data)
        except OSError as exc:
            print(f"[echo] {peer} error: {exc}", flush=True)
        finally:
            print(f"[echo] close {peer}", flush=True)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9999)
    args = ap.parse_args()

    with Server((args.host, args.port), Echo) as srv:
        print(f"[echo] listening on {args.host}:{args.port}", flush=True)
        srv.serve_forever()
