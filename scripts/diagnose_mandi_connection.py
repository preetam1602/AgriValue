"""Check public HTTPS connectivity without sending or printing API credentials."""
import concurrent.futures
import json
import socket
import ssl
import time

import httpx


def check(host):
    start = time.monotonic()
    result = {"host": host}
    stage = "DNS"
    try:
        result["addresses"] = sorted({item[4][0] for item in socket.getaddrinfo(
            host, 443, type=socket.SOCK_STREAM)})
        stage = "TCP"
        with socket.create_connection((host, 443), timeout=10) as sock:
            result["tcp"] = "connected"
            stage = "TLS"
            with ssl.create_default_context().wrap_socket(sock, server_hostname=host) as tls:
                result["tls"] = tls.version()
                stage = "HTTP"
                tls.settimeout(15)
                tls.sendall((f"GET / HTTP/1.1\r\nHost: {host}\r\n"
                             "User-Agent: AgriValue-connectivity-check/1.0\r\n"
                             "Connection: close\r\n\r\n").encode("ascii"))
                result["response_line"] = tls.recv(4096).split(b"\r\n", 1)[0].decode(
                    "ascii", errors="replace")
        stage = "HTTP client"
        response = httpx.get(f"https://{host}/", timeout=15, follow_redirects=False)
        result["httpx_status"] = response.status_code
    except Exception as exc:
        result.update(failed_stage=stage, error=type(exc).__name__)
    result["seconds"] = round(time.monotonic() - start, 1)
    return result


if __name__ == "__main__":
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        for result in pool.map(check, ["api.data.gov.in", "www.data.gov.in", "example.com"]):
            print(json.dumps(result), flush=True)
