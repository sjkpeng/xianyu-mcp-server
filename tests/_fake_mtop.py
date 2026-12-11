"""本地假 mtop 服务：用于测试 Set-Cookie 捕获与令牌过期自动重试，不访问真实闲鱼。"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


def parse_cookie_header(header: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in (header or "").split(";"):
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


class FakeMtop:
    def __init__(self) -> None:
        self.valid_tokens = {"freshtk"}
        self.issued_token = "freshtk"
        self.issued_enc = "freshenc"
        # 令牌过期响应是否通过 Set-Cookie 下发新令牌
        self.issue_on_expired = True
        self.partitioned = True
        self.requests: list[dict] = []
        self.rotate_on_success = False
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                parsed = urlparse(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                cookies = parse_cookie_header(self.headers.get("Cookie", ""))
                api = (parse_qs(parsed.query).get("api") or [""])[0]
                outer.requests.append({"path": parsed.path, "api": api, "cookies": cookies})

                token = cookies.get("_m_h5_tk", "").split("_")[0]
                set_cookies: list[str] = []
                if "/mtop.taobao.idlemessage.pc.login.token/" in parsed.path and "_m_h5_tk" not in cookies:
                    # 仅把“不带 _m_h5_tk、只带 cookie2”的请求视为领取新令牌的 bootstrap 请求
                    body = {"ret": ["FAIL_SYS_TOKEN_EMPTY::令牌为空"]}
                    set_cookies = outer._token_cookies()
                elif token in outer.valid_tokens:
                    body = {"ret": ["SUCCESS::调用成功"], "data": {"accessToken": "access-token-value"}}
                    if outer.rotate_on_success:
                        set_cookies = outer._token_cookies()
                else:
                    body = {"ret": ["FAIL_SYS_TOKEN_EXOIRED::令牌过期"]}
                    if outer.issue_on_expired:
                        set_cookies = outer._token_cookies()
                raw = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                for c in set_cookies:
                    self.send_header("Set-Cookie", c)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def _token_cookies(self) -> list[str]:
        attrs = "; Path=/; SameSite=None; Secure" + ("; Partitioned" if self.partitioned else "")
        return [f"_m_h5_tk={self.issued_token}_1700000000000{attrs}", f"_m_h5_tk_enc={self.issued_enc}{attrs}"]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
