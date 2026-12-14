"""Integration tests verifying Nginx HTTPS + bcrypt Basic Auth reverse proxy isolation."""
import base64
import crypt
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading
import time

import httpx
import pytest


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_tcp(host: str, port: int, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.05)
    raise TimeoutError(f"Port {host}:{port} did not become ready within {timeout}s")


def _auth_header(user: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {token}"}


@pytest.mark.skipif(
    shutil.which("nginx") is None or shutil.which("openssl") is None,
    reason="nginx or openssl not available",
)
def test_nginx_https_basic_auth_and_header_stripping(tmp_path: Path):
    nginx_bin = shutil.which("nginx")
    assert nginx_bin is not None

    # 1. Start a local header-echo upstream bound to 127.0.0.1
    class EchoHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = json.dumps(
                {
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):  # noqa: A002
            return

    echo_port = _free_port()
    echo_server = HTTPServer(("127.0.0.1", echo_port), EchoHandler)
    echo_thread = threading.Thread(target=echo_server.serve_forever, daemon=True)
    echo_thread.start()

    # 2. Start real Literature Lab FastAPI server in an isolated subprocess on 127.0.0.1
    app_port = _free_port()
    data_dir = tmp_path / "litlab_data"
    data_dir.mkdir(parents=True)
    repo_root = Path(__file__).resolve().parent.parent
    app_env = os.environ.copy()
    app_env.update(
        {
            "LITERATURE_LAB_DATA_DIR": str(data_dir),
            "LITERATURE_LAB_HOST": "127.0.0.1",
            "LITERATURE_LAB_PORT": str(app_port),
            "LITERATURE_LAB_CROSSREF_ENABLED": "false",
            "LITERATURE_LAB_AUTO_INGEST": "false",
            "LITERATURE_LAB_LLM_PROVIDER": "openai",
            "LITERATURE_LAB_EMBED_MODEL": "",
            "OPENAI_BASE_URL": "",
            "OPENAI_API_KEY": "",
            "OPENAI_MODEL": "",
            "OPENAI_EMBEDDING_BASE_URL": "",
            "OPENAI_EMBEDDING_API_KEY": "",
            "OPENAI_EMBEDDING_MODEL": "",
            "OPENAI_EMBEDDING_DIMENSIONS": "",
            "GCP_LLM_BRIDGE_BASE_URL": "",
            "GCP_LLM_BRIDGE_API_KEY": "",
            "GCP_LLM_BRIDGE_EMBEDDING_MODEL": "",
            "GCP_LLM_BRIDGE_EMBEDDING_DIMENSIONS": "",
        }
    )
    app_proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(app_port),
        ],
        cwd=str(repo_root),
        env=app_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    nginx_proc = None
    try:
        _wait_tcp("127.0.0.1", app_port, timeout=15.0)
        health = httpx.get(f"http://127.0.0.1:{app_port}/healthz", timeout=3.0)
        assert health.status_code == 200
        assert health.json() == {"ok": True}

        # 3. Create temp TLS cert and bcrypt ($2b$) htpasswd file (mode 0640)
        cert_path = tmp_path / "cert.pem"
        key_path = tmp_path / "key.pem"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                str(key_path),
                "-out",
                str(cert_path),
                "-days",
                "1",
                "-subj",
                "/CN=127.0.0.1",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        username = "researcher"
        password = "p0-strong-test-password"
        hashed = crypt.crypt(password, crypt.mksalt(crypt.METHOD_BLOWFISH))
        assert hashed.startswith("$2")
        htpasswd_path = tmp_path / "literature-lab.htpasswd"
        htpasswd_path.write_text(f"{username}:{hashed}\n", encoding="utf-8")
        os.chmod(htpasswd_path, 0o640)

        for sub in ("body_temp", "proxy_temp", "fastcgi_temp", "uwsgi_temp", "scgi_temp"):
            (tmp_path / sub).mkdir()

        https_echo_port = _free_port()
        https_app_port = _free_port()
        conf_path = tmp_path / "nginx.conf"
        conf_path.write_text(
            f"""
worker_processes 1;
pid {tmp_path}/nginx.pid;
error_log {tmp_path}/error.log warn;

events {{
    worker_connections 64;
}}

http {{
    access_log {tmp_path}/access.log;
    client_body_temp_path {tmp_path}/body_temp;
    proxy_temp_path {tmp_path}/proxy_temp;
    fastcgi_temp_path {tmp_path}/fastcgi_temp;
    uwsgi_temp_path {tmp_path}/uwsgi_temp;
    scgi_temp_path {tmp_path}/scgi_temp;

    limit_req_zone $binary_remote_addr zone=litlab_auth:10m rate=300r/m;

    server {{
        listen 127.0.0.1:{https_echo_port} ssl;
        ssl_certificate     {cert_path};
        ssl_certificate_key {key_path};
        ssl_protocols       TLSv1.2 TLSv1.3;
        client_max_body_size 100m;

        auth_basic           "Literature Lab";
        auth_basic_user_file {htpasswd_path};
        limit_req            zone=litlab_auth burst=50 nodelay;
        limit_req_status     429;

        location /api/ {{
            proxy_pass http://127.0.0.1:{echo_port};
            proxy_http_version 1.1;
            proxy_set_header Connection "";
            proxy_set_header Authorization "";
            proxy_set_header Host $host;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
            proxy_buffering off;
        }}

        location / {{
            proxy_pass http://127.0.0.1:{echo_port};
            proxy_set_header Authorization "";
            proxy_set_header Host $host;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
        }}
    }}

    server {{
        listen 127.0.0.1:{https_app_port} ssl;
        ssl_certificate     {cert_path};
        ssl_certificate_key {key_path};
        ssl_protocols       TLSv1.2 TLSv1.3;
        client_max_body_size 100m;

        auth_basic           "Literature Lab";
        auth_basic_user_file {htpasswd_path};
        limit_req            zone=litlab_auth burst=50 nodelay;
        limit_req_status     429;

        location /api/ {{
            proxy_pass http://127.0.0.1:{app_port};
            proxy_http_version 1.1;
            proxy_set_header Connection "";
            proxy_set_header Authorization "";
            proxy_set_header Host $host;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
            proxy_buffering off;
        }}

        location / {{
            proxy_pass http://127.0.0.1:{app_port};
            proxy_set_header Authorization "";
            proxy_set_header Host $host;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
        }}
    }}
}}
""",
            encoding="utf-8",
        )

        subprocess.run(
            [nginx_bin, "-t", "-p", str(tmp_path), "-c", str(conf_path), "-e", str(tmp_path / "error.log")],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

        nginx_proc = subprocess.Popen(
            [
                nginx_bin,
                "-g",
                "daemon off;",
                "-p",
                str(tmp_path),
                "-c",
                str(conf_path),
                "-e",
                str(tmp_path / "error.log"),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        _wait_tcp("127.0.0.1", https_echo_port, timeout=10.0)
        _wait_tcp("127.0.0.1", https_app_port, timeout=10.0)

        with httpx.Client(verify=False, timeout=5.0) as client:
            # A. Header-echo server: reject unauthenticated and wrong credentials; strip Authorization on pass
            for path in ("/", "/api/projects"):
                r_unauth = client.get(f"https://127.0.0.1:{https_echo_port}{path}")
                assert r_unauth.status_code == 401
                r_wrong = client.get(
                    f"https://127.0.0.1:{https_echo_port}{path}",
                    headers=_auth_header(username, "wrong-password"),
                )
                assert r_wrong.status_code == 401
                r_ok = client.get(
                    f"https://127.0.0.1:{https_echo_port}{path}",
                    headers=_auth_header(username, password),
                )
                assert r_ok.status_code == 200
                echoed = r_ok.json()
                assert echoed["path"] == path
                assert "authorization" not in echoed["headers"]
                assert echoed["headers"].get("x-forwarded-proto") == "https"

            # B. Real Literature Lab backend behind HTTPS Basic Auth proxy
            for path in ("/", "/api/projects", "/api/status", "/api/llm/models", "/api/llm/usage"):
                r_unauth = client.get(f"https://127.0.0.1:{https_app_port}{path}")
                assert r_unauth.status_code == 401
            r_unauth_stream = client.post(
                f"https://127.0.0.1:{https_app_port}/api/llm/test-stream",
                json={"prompt": "hi"},
            )
            assert r_unauth_stream.status_code == 401

            r_root = client.get(
                f"https://127.0.0.1:{https_app_port}/",
                headers=_auth_header(username, password),
            )
            assert r_root.status_code == 200
            assert "Literature Lab" in r_root.text

            r_projects = client.get(
                f"https://127.0.0.1:{https_app_port}/api/projects",
                headers=_auth_header(username, password),
            )
            assert r_projects.status_code == 200
            assert r_projects.json() == []

            r_status = client.get(
                f"https://127.0.0.1:{https_app_port}/api/status",
                headers=_auth_header(username, password),
            )
            assert r_status.status_code == 200
            status_payload = r_status.json()
            assert status_payload["provider"] == "openai"
            assert status_payload["openai"]["configured"] is False
            assert status_payload["embedding"]["mode"] == "keyword_only"
    finally:
        if nginx_proc is not None:
            nginx_proc.terminate()
            try:
                nginx_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                nginx_proc.kill()
        echo_server.shutdown()
        echo_server.server_close()
        app_proc.terminate()
        try:
            app_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            app_proc.kill()
