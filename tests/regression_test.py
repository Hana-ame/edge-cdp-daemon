#!/usr/bin/env python3
"""全量自动化回归测试（覆盖 Python / Node / C++ 三端实现）。

用法：
  # 跑全部三端（自动编译 C++ 或用 --cpp-bin 指定已有可执行文件）
  python tests/regression_test.py

  # 仅跑指定实现（例如 CI 中单独测 Python/Node 或单独测 C++ exe）
  python tests/regression_test.py --only python node
  python tests/regression_test.py --only cpp --cpp-bin dist/edge-cdp-daemon-cpp-win64.exe
"""
import argparse
import base64
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
import ws_smoke  # noqa: E402

TOKEN = "reg-test-secret-token-0123456789abcdef"
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
ISO_MS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_http_ready(port, token=None, timeout=15.0):
    deadline = time.time() + timeout
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    while time.time() < deadline:
        try:
            st, _, b = ws_smoke.http_req(port, "/json/version", headers=headers, timeout=1)
            if st == 200 and b"webSocketDebuggerUrl" in b:
                return
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.1)
    raise RuntimeError(f"port {port} did not become ready within {timeout}s")


def terminate_proc(proc):
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
            proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            pass


def start_mock(mock_port, extra_env=None):
    env = dict(os.environ)
    if extra_env:
        env.update(extra_env)
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "tests" / "mock_cdp.py"), str(mock_port)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    if extra_env and extra_env.get("MOCK_HTTP_404") == "1":
        # This mock answers 404 to HTTP by design, so "ready" means the mock is up, not 200.
        deadline = time.time() + 10.0
        while time.time() < deadline:
            try:
                st, _, _ = ws_smoke.http_req(mock_port, "/json/version", timeout=1)
                if st == 404:
                    return proc
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.1)
        terminate_proc(proc)
        raise RuntimeError(f"mock port {mock_port} did not become ready within 10s")
    wait_http_ready(mock_port, token=None, timeout=10.0)
    return proc


def test_bad_upstream_accept(name, base_cmd, tmpdir):
    """验证三端在缺失或大小写错误的 Sec-WebSocket-Accept 时均拒绝握手。"""
    for mode in ("missing", "wrong_case"):
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.listen(4)

        def accept_one(srv_sock=srv, m=mode):
            srv_sock.settimeout(8.0)
            try:
                c, _ = srv_sock.accept()
                c.settimeout(5.0)
                buf = b""
                while b"\r\n\r\n" not in buf:
                    ch = c.recv(4096)
                    if not ch:
                        break
                    buf += ch
                key = ""
                for line in buf.decode("utf-8", "replace").split("\r\n")[1:]:
                    if line.lower().startswith("sec-websocket-key:"):
                        key = line.split(":", 1)[1].strip()
                        break
                acc = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
                if m == "missing":
                    resp = (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\nConnection: Upgrade\r\n\r\n"
                    )
                else:
                    # 翻转 Base64 字母大小写（Base64 大小写敏感，必须拒绝）
                    bad_acc = acc.swapcase()
                    assert bad_acc != acc
                    resp = (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {bad_acc}\r\n\r\n"
                    )
                c.sendall(resp.encode())
                time.sleep(0.2)
                c.close()
            except Exception:  # noqa: BLE001
                pass
            finally:
                srv_sock.close()

        t = threading.Thread(target=accept_one, daemon=True)
        t.start()
        port_file = tmpdir / f"DevToolsActivePort_{name}_{mode}"
        port_file.write_text(f"{port}\n/devtools/browser/mock-uuid\n", encoding="utf-8")
        env = dict(os.environ)
        env["CDP_DEVTOOLS_PORT_FILE"] = str(port_file)
        env["CDP_DAEMON_TOKEN"] = TOKEN
        env["CDP_CONNECT_TIMEOUT"] = "5"
        listen_port = free_port()
        proc = subprocess.run(
            base_cmd + ["--port", str(listen_port)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=10,
        )
        t.join(timeout=3)
        assert proc.returncode != 0, (
            f"[{name}] should reject upstream handshake with {mode} Sec-WebSocket-Accept, "
            f"got rc={proc.returncode}, out={proc.stdout.decode('utf-8', 'replace')}"
        )


def test_open_mode_default(name, base_cmd, port_file):
    """验证默认不开 auth，且 GET / 与 Chrome/Edge 一致（200 text/html; charset=UTF-8 空 body）。"""
    listen_port = free_port()
    env = dict(os.environ)
    env["CDP_DEVTOOLS_PORT_FILE"] = str(port_file)
    env.pop("CDP_DAEMON_TOKEN", None)
    env["CDP_CONNECT_TIMEOUT"] = "10"

    proc = subprocess.Popen(
        base_cmd + ["--port", str(listen_port)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        wait_http_ready(listen_port, token=None, timeout=15.0)
        ws_smoke.AUTH_TOKEN = ""

        # 无 Authorization 头可直接访问 /json/version
        st, _, b = ws_smoke.http_req(listen_port, "/json/version")
        assert st == 200 and b"webSocketDebuggerUrl" in b, (st, b)

        # GET / 与 Chrome/Edge 一致：200 text/html; charset=UTF-8，空 body，不带 daemon 自定义头
        st, h, b = ws_smoke.http_req(listen_port, "/")
        assert st == 200, (st, h, b)
        if name == "cpp":
            # C++ 与 Chrome/Edge 一致：200 text/html; charset=UTF-8，空 body，不带 daemon 自定义头
            assert h.get("content-type") == "text/html; charset=UTF-8", h
            assert b == b"", b
            assert "x-cdp-daemon-auth" not in h, h
        else:
            # Python/Node 参考实现保留旧鉴权 banner
            assert h.get("x-cdp-daemon-auth") == "off", h
            assert b"Auth: OFF" in b, b
            assert b"--token" in b and b"CDP_DAEMON_TOKEN" in b and b"Authorization: Bearer" in b, b

        # 无 Authorization 头可直接建立 WS 连接并收发 CDP
        c = ws_smoke.WSClient("127.0.0.1", listen_port, ws_smoke.WS_PATH)
        c.send_text({"id": 1, "method": "Browser.getVersion"})
        r, _ = ws_smoke.recv_until_id(c, 1)
        assert r["result"]["product"] == "MockEdge/1.0", r
        c.close()

        # 默认 0.0.0.0 允许非回环 Host 并正确改写 webSocketDebuggerUrl
        code, _, b_lan = ws_smoke.raw_http(listen_port, (
            f"GET /json/version HTTP/1.1\r\nHost: 192.168.1.50:{listen_port}\r\n"
            "Connection: close\r\n\r\n"
        ).encode())
        assert code == 200 and f"ws://192.168.1.50:{listen_port}{ws_smoke.WS_PATH}".encode() in b_lan, (code, b_lan)

        # Origin 与非法 Host 端口仍返回 403 / 421
        code, _, _ = ws_smoke.raw_http(listen_port, (
            f"GET /json/version HTTP/1.1\r\nHost: 127.0.0.1:{listen_port}\r\n"
            "Origin: https://evil.example\r\nConnection: close\r\n\r\n"
        ).encode())
        assert code == 403, code
        code, _, _ = ws_smoke.raw_http(listen_port, (
            f"GET /json/version HTTP/1.1\r\nHost: [::1]:99999\r\n"
            "Connection: close\r\n\r\n"
        ).encode())
        assert code == 421, code
    finally:
        terminate_proc(proc)
        out_txt = proc.stdout.read().decode("utf-8", "replace") if proc.stdout else ""
        assert f"http://0.0.0.0:{listen_port}" in out_txt, f"[{name}] expected 0.0.0.0 in startup log: {out_txt}"


def test_synthesized_json_version(name, base_cmd, tmpdir):
    """Browser HTTP returns 404 (Edge remote-debugging channel): daemon synthesizes the full HTTP API."""
    mock_port = free_port()
    mock_proc = start_mock(mock_port, extra_env={"MOCK_HTTP_404": "1"})
    port_file = tmpdir / f"DevToolsActivePort_404_{name}"
    port_file.write_text(f"{mock_port}\n/devtools/browser/mock-uuid\n", encoding="utf-8")
    listen_port = free_port()
    env = dict(os.environ)
    env["CDP_DEVTOOLS_PORT_FILE"] = str(port_file)
    env.pop("CDP_DAEMON_TOKEN", None)
    env["CDP_CONNECT_TIMEOUT"] = "10"
    proc = subprocess.Popen(
        base_cmd + ["--port", str(listen_port)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    host = f"192.168.1.50:{listen_port}"

    def raw(method, path, req_host=host, extra=""):
        return ws_smoke.raw_http(listen_port, (
            f"{method} {path} HTTP/1.1\r\nHost: {req_host}\r\n{extra}"
            "Connection: close\r\n\r\n"
        ).encode())

    try:
        wait_http_ready(listen_port, token=None, timeout=15.0)
        ws_smoke.AUTH_TOKEN = ""

        # 上游浏览器 HTTP 确实是 404
        st_up, _, _ = ws_smoke.http_req(mock_port, "/json/version")
        assert st_up == 404, st_up

        # daemon 本地合成 /json/version，且按请求 Host 改写 webSocketDebuggerUrl
        code, _, b = raw("GET", "/json/version")
        assert code == 200, (code, b)
        data = json.loads(b.decode("utf-8"))
        assert data.get("webSocketDebuggerUrl") == (
            f"ws://{host}/devtools/browser/mock-uuid"), data
        assert data.get("Browser") == "MockEdge/1.0", data
        assert data.get("Protocol-Version") == "1.3", data

        # HEAD 同样 200 且无 body
        st_h, h_h, b_h = raw("HEAD", "/json/version", req_host=f"127.0.0.1:{listen_port}")
        assert st_h == 200 and b_h == b"", (st_h, b_h)
        assert int(h_h.get("content-length", "0")) > 0, h_h

        # /json/list 和 /json：从 Target.getTargets 合成，page 级 WS URL 指向 daemon
        for path in ("/json/list", "/json"):
            st_l, _, b_l = raw("GET", path)
            assert st_l == 200, (path, st_l, b_l)
            arr = json.loads(b_l.decode("utf-8"))
            assert len(arr) == 1 and arr[0]["id"] == "T1", (path, arr)
            assert arr[0]["type"] == "page" and arr[0]["title"] == "Mock Page", arr[0]
            assert arr[0]["url"] == "https://mock.local/", arr[0]
            assert arr[0]["webSocketDebuggerUrl"] == f"ws://{host}/devtools/page/T1", arr[0]
            assert f"ws={host}/devtools/page/T1" in arr[0]["devtoolsFrontendUrl"], arr[0]

        # PUT /json/new?url=...：Chrome/Edge 把整个 "url=..." 当原始 URL 解析（非法 -> about:blank）；
        # C++ 生产实现与浏览器一致，Python/Node 参考实现保留旧的 ?url= 兼容行为。
        st_n, _, b_n = raw("PUT", "/json/new?url=https%3A%2F%2Fexample.com%2Fa%20b")
        assert st_n == 200, (st_n, b_n)
        new_t = json.loads(b_n.decode("utf-8"))
        new_id = new_t["id"]
        assert new_id and new_id != "T1", new_t
        expected_url = "about:blank" if name == "cpp" else "https://example.com/a b"
        assert new_t["type"] == "page" and new_t["url"] == expected_url, new_t
        assert new_t["webSocketDebuggerUrl"] == f"ws://{host}/devtools/page/{new_id}", new_t

        # /json/activate/<id>：调用 Target.activateTarget；不存在返回 404
        st_a, _, b_a = raw("GET", "/json/activate/T1")
        assert st_a == 200 and b_a.strip() == b"Target activated", (st_a, b_a)
        st_a2, _, _ = raw("GET", "/json/activate/NOPE")
        assert st_a2 == 404, st_a2

        # /json/close/<id>：调用 Target.closeTarget，列表随之更新
        st_c, _, b_c = raw("GET", f"/json/close/{new_id}")
        assert st_c == 200 and b_c.strip() == b"Target is closing", (st_c, b_c)
        st_c2, _, _ = raw("GET", "/json/close/NOPE")
        assert st_c2 == 404, st_c2
        st_l2, _, b_l2 = raw("GET", "/json/list")
        ids = [x["id"] for x in json.loads(b_l2.decode("utf-8"))]
        assert ids == ["T1"], ids
        st_l3, _, _ = raw("HEAD", f"/json/list", req_host=f"127.0.0.1:{listen_port}")
        assert st_l3 == 200, st_l3

        # /json/protocol：返回 protocol 形状的 JSON
        st_p, _, b_p = raw("GET", "/json/protocol")
        assert st_p == 200, (st_p, b_p)
        proto = json.loads(b_p.decode("utf-8"))
        assert proto.get("version", {}).get("major") == "1", proto
        assert isinstance(proto.get("domains"), list), proto

        if name == "cpp":
            # C++ 对齐 Chromium DevTools HTTP 接口的补齐项（python/node 参考实现未同步）
            # 1) /json/version 带 File-Path-Style；target 条目带 faviconUrl / parentId
            st_v2, _, b_v2 = raw("GET", "/json/version")
            v2 = json.loads(b_v2.decode("utf-8"))
            assert v2.get("File-Path-Style") in ("windows", "posix"), v2
            st_l4, _, b_l4 = raw("GET", "/json/list")
            first = json.loads(b_l4.decode("utf-8"))[0]
            assert first.get("faviconUrl") == "https://mock.local/favicon.ico", first
            assert first.get("parentId") == "P0", first

            # 2) /json/new 只接受 PUT（GET 返回 405）
            st_gnew, _, b_gnew = raw("GET", "/json/new?url=https://nope.local/")
            assert st_gnew == 405, (st_gnew, b_gnew)

            # 3) /json/new 原生 URL 形式 + for_tab；mock 按 forTab 创建 type=tab 的 target
            st_rn, _, b_rn = raw("PUT", "/json/new?https://raw.example.com/a%20b&for_tab")
            assert st_rn == 200, (st_rn, b_rn)
            rt = json.loads(b_rn.decode("utf-8"))
            assert rt["type"] == "tab" and rt["url"] == "", rt
            assert rt["id"] and rt["webSocketDebuggerUrl"] == f"ws://{host}/devtools/page/{rt['id']}", rt
            st_ld, _, b_ld = raw("GET", "/json/list")
            ids_d = [x["id"] for x in json.loads(b_ld.decode("utf-8"))]
            assert rt["id"] not in ids_d, ids_d
            st_lt, _, b_lt = raw("GET", "/json/list?for_tab")
            tabs = [x for x in json.loads(b_lt.decode("utf-8")) if x["type"] == "tab"]
            assert any(x["id"] == rt["id"] for x in tabs), tabs
            st_lt2, _, b_lt2 = raw("GET", "/json?for_tab")
            assert st_lt2 == 200 and any(
                x["id"] == rt["id"] for x in json.loads(b_lt2.decode("utf-8"))), b_lt2

            # 4) /json/* 按浏览器产品对齐：Chrome 用 appspot 前端模板 + Chrome 59-domain 协议，
            #    Edge 用 aka.ms 前端模板 + Edge 62-domain 协议
            wb = ws_smoke.WSClient("127.0.0.1", listen_port, ws_smoke.WS_PATH)
            wb.send_text({"id": 10, "method": "Mock.setBrowserVersion", "params": {
                "product": "Chrome/159.0.8154.112",
                "protocolVersion": "1.3",
                "revision": "@320e043c27115e490236803d38a3bac84239eff5",
                "userAgent": "MockUA/1.0",
                "jsVersion": "11.0",
            }})
            rset, _ = ws_smoke.recv_until_id(wb, 10)
            assert "error" not in rset, rset
            st_vc, _, b_vc = raw("GET", "/json/version")
            vc = json.loads(b_vc.decode("utf-8"))
            assert vc.get("Browser") == "Chrome/159.0.8154.112", vc
            assert vc.get("WebKit-Version") == "537.36 (@320e043c27115e490236803d38a3bac84239eff5)", vc
            st_lc, _, b_lc = raw("GET", "/json/list")
            fc = json.loads(b_lc.decode("utf-8"))[0]
            assert fc.get("devtoolsFrontendUrl") == (
                "https://chrome-devtools-frontend.appspot.com/serve_rev/@320e043c27115e490236803d38a3bac84239eff5/"
                f"inspector.html?ws={host}/devtools/page/T1"), fc
            st_pc, _, b_pc = raw("GET", "/json/protocol")
            assert st_pc == 200, st_pc
            proto_c = json.loads(b_pc.decode("utf-8"))
            dc = proto_c.get("domains", [])
            assert len(dc) == 59, len(dc)
            names_c = {d.get("domain") for d in dc}
            assert not ({"EdgeDOMMemory", "EdgeDevToolsSnapshot", "EdgeTesting"} & names_c), names_c
            target_c = next(d for d in dc if d.get("domain") == "Target")
            ti_c = next(t for t in target_c.get("types", []) if t.get("id") == "TargetInfo")
            props_c = {x.get("name") for x in ti_c.get("properties", [])}
            assert "embedderData" in props_c and "pid" not in props_c, props_c
            runtime = next((d for d in dc if d.get("domain") == "Runtime"), None)
            page_dom = next((d for d in dc if d.get("domain") == "Page"), None)
            assert runtime and any(c.get("name") == "evaluate" for c in runtime.get("commands", [])), "Runtime.evaluate missing"
            assert page_dom and any(c.get("name") == "navigate" for c in page_dom.get("commands", [])), "Page.navigate missing"

            # 5) /devtools/* 404 兜底：302 指向浏览器内置 devtools:// 前端（保留路径与查询串）
            st_dv, h_dv, b_dv = raw("GET", "/devtools/inspector.html?ws=127.0.0.1:1/devtools/page/T1")
            assert st_dv == 302, (st_dv, b_dv)
            assert h_dv.get("location") == (
                "devtools://devtools/bundled/inspector.html?ws=127.0.0.1:1/devtools/page/T1"), h_dv
            assert b_dv == b"", b_dv

            # 6) /json/activate|close 错误响应的 content-type 与安全响应头对齐 Chromium
            st_an, h_an, b_an = raw("GET", "/json/activate/NOPE")
            assert st_an == 404 and h_an.get("content-type") == "application/json; charset=UTF-8", (st_an, h_an)
            assert h_an.get("cross-origin-opener-policy") == "same-origin", h_an
            assert h_an.get("x-frame-options") == "DENY", h_an

            # 7) WS /devtools/browser 只接受精确 uuid（Chrome/Edge 159 实测：其他 uuid 返回 404）
            try:
                ws_smoke.WSClient("127.0.0.1", listen_port, "/devtools/browser/other-uuid")
                raise AssertionError("wrong browser uuid should be rejected")
            except ConnectionError as e:
                assert " 404 " in str(e) + " ", e

            # 8) 切到 Edge 产品串后：WebKit-Version 包装 + Edge aka.ms 模板 + Edge 62-domain 协议
            wb.send_text({"id": 11, "method": "Mock.setBrowserVersion", "params": {
                "product": "Edg/159.0.4402.78",
                "protocolVersion": "1.3",
                "revision": "@61046c966d521af1a09faa023fb22cbcbb7fe70e",
                "userAgent": "MockUA/1.0",
                "jsVersion": "11.0",
            }})
            rset, _ = ws_smoke.recv_until_id(wb, 11)
            assert "error" not in rset, rset
            st_v3, _, b_v3 = raw("GET", "/json/version")
            v3 = json.loads(b_v3.decode("utf-8"))
            assert v3.get("Browser") == "Edg/159.0.4402.78", v3
            assert v3.get("WebKit-Version") == "537.36 (@61046c966d521af1a09faa023fb22cbcbb7fe70e)", v3
            st_l5, _, b_l5 = raw("GET", "/json/list")
            e0 = json.loads(b_l5.decode("utf-8"))[0]
            assert e0.get("devtoolsFrontendUrl") == (
                "https://aka.ms/docs-landing-page/serve_rev/@61046c966d521af1a09faa023fb22cbcbb7fe70e/"
                f"inspector.html?ws={host}/devtools/page/T1"), e0
            st_pe, _, b_pe = raw("GET", "/json/protocol")
            assert st_pe == 200, st_pe
            proto_e = json.loads(b_pe.decode("utf-8"))
            de = proto_e.get("domains", [])
            assert len(de) == 62, len(de)
            names_e = {d.get("domain") for d in de}
            assert {"EdgeDOMMemory", "EdgeDevToolsSnapshot", "EdgeTesting"} <= names_e, "Edge domains missing"
            target_e = next(d for d in de if d.get("domain") == "Target")
            ti_e = next(t for t in target_e.get("types", []) if t.get("id") == "TargetInfo")
            props_e = {x.get("name") for x in ti_e.get("properties", [])}
            assert "pid" in props_e, props_e
            anim_e = next(d for d in de if d.get("domain") == "Animation")
            assert any(e.get("name") == "svgAnimationRegistered" for e in anim_e.get("events", [])), anim_e
            wb.close()

            # 9) / 与未知路径：与 Chrome/Edge 一致（/ 空 200 text/html; charset=UTF-8；未知路径空 404 text/html）
            st_r, h_r, b_r = raw("GET", "/")
            assert st_r == 200 and b_r == b"", (st_r, b_r)
            assert h_r.get("content-type") == "text/html; charset=UTF-8", h_r
            assert "x-cdp-daemon-auth" not in h_r, h_r
            st_o, h_o, b_o = raw("GET", "/definitely-unknown")
            assert st_o == 404 and b_o == b"", (st_o, b_o)
            assert h_o.get("content-type") == "text/html", h_o

        if name != "cpp":
            # Python/Node 参考实现保留旧的合成 HTML 首页
            st_r, _, b_r = raw("GET", "/")
            assert st_r == 200, (st_r, b_r)
            low = b_r.lower()
            assert b"<html" in low and b"/json/list" in low and b"auth:" in low, b_r[:200]
            st_o, _, _ = ws_smoke.http_req(listen_port, "/definitely-unknown")
            assert st_o == 404, st_o
    finally:
        terminate_proc(proc)
        terminate_proc(mock_proc)


def test_no_focus_and_audit_and_stress(name, base_cmd, port_file, tmpdir):
    """验证 --no-focus（WS + HTTP）、--log 审计 JSONL 脱敏与毫秒时间戳、并发断开压测。"""
    listen_port = free_port()
    audit_path = tmpdir / f"audit_{name}.jsonl"
    env = dict(os.environ)
    env["CDP_DEVTOOLS_PORT_FILE"] = str(port_file)
    env["CDP_DAEMON_TOKEN"] = TOKEN
    env["CDP_CONNECT_TIMEOUT"] = "10"

    proc = subprocess.Popen(
        base_cmd + ["--host", "127.0.0.1", "--port", str(listen_port), "--no-focus", "--log", str(audit_path)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        wait_http_ready(listen_port, token=TOKEN, timeout=15.0)
        ws_smoke.AUTH_TOKEN = TOKEN

        # 显式 --host 127.0.0.1 时，非回环 Host 返回 421
        code, _, _ = ws_smoke.raw_http(listen_port, (
            f"GET /json/version HTTP/1.1\r\nHost: evil.example:{listen_port}\r\n"
            f"Authorization: Bearer {TOKEN}\r\nConnection: close\r\n\r\n"
        ).encode())
        assert code == 421, code
        # 触发一次 401 以验证审计日志不记录 token
        code, _, _ = ws_smoke.raw_http(listen_port, (
            f"GET /json/version HTTP/1.1\r\nHost: 127.0.0.1:{listen_port}\r\n"
            "Authorization: Bearer LEAK_CHECK_WRONG_TOKEN\r\nConnection: close\r\n\r\n"
        ).encode())
        assert code == 401, code

        c = ws_smoke.WSClient("127.0.0.1", listen_port, ws_smoke.WS_PATH)
        c.send_text({"id": 1, "method": "Mock.resetStats"})
        ws_smoke.recv_until_id(c, 1)

        # 1. --no-focus: Target.createTarget 注入 background: true
        c.send_text({
            "id": 2,
            "method": "Target.createTarget",
            "params": {"url": "https://secret-param.local/SECRET_PARAM_SHOULD_NOT_APPEAR"},
        })
        r, _ = ws_smoke.recv_until_id(c, 2)
        assert r["result"].get("targetId"), r

        # 2. --no-focus: Target.activateTarget & Page.bringToFront（含无 id）全部本地屏蔽
        c.send_text({"id": 3, "method": "Target.activateTarget", "params": {"targetId": "T1"}})
        r, _ = ws_smoke.recv_until_id(c, 3)
        assert r == {"id": 3, "result": {}}, r
        c.send_text({"id": 4, "method": "Page.bringToFront"})
        r, _ = ws_smoke.recv_until_id(c, 4)
        assert r == {"id": 4, "result": {}}, r
        c.send_text({"method": "Target.activateTarget", "params": {"targetId": "T1"}})
        c.send_text({"method": "Page.bringToFront"})

        # 3. --no-focus: HTTP /json/activate/<id> 同样本地屏蔽，不转发给浏览器
        st, _, body = ws_smoke.http_req(listen_port, "/json/activate/T1")
        assert st == 200 and body == b"Target activated", (st, body)

        # 核对 mock 状态：background=True，activate_count=0，http_activate_count=0
        c.send_text({"id": 5, "method": "Mock.getState"})
        st_r, _ = ws_smoke.recv_until_id(c, 5)
        state = st_r["result"]
        assert state["last_create_target_params"].get("background") is True, state
        assert state["activate_count"] == 0, state
        assert state["http_activate_count"] == 0, state

        # 4. 并发连接/广播/快速断开压测（验证 C++ WsConn RAII 与 Python wlock 无竞态崩溃）
        errors = []

        def churn_worker(idx):
            try:
                for j in range(5):
                    cli = ws_smoke.WSClient("127.0.0.1", listen_port, ws_smoke.WS_PATH, timeout=5)
                    cli.send_text({"id": j + 1, "method": "Browser.getVersion"})
                    if (idx + j) % 2 == 0:
                        cli.recv_json()
                    cli.close()
            except Exception as e:  # noqa: BLE001
                errors.append(f"worker {idx}: {e}")

        threads = [threading.Thread(target=churn_worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
        assert not errors, errors

        # 确认守护进程在压测后依然健康
        c.send_text({"id": 6, "method": "Browser.getVersion"})
        r, _ = ws_smoke.recv_until_id(c, 6)
        assert r["result"]["product"] == "MockEdge/1.0", r
        c.close()
        time.sleep(0.2)

        # 5. 校验审计日志 JSONL 格式、毫秒时间戳与脱敏
        raw_audit = audit_path.read_text(encoding="utf-8")
        assert TOKEN not in raw_audit, "Bearer token leaked into audit log!"
        assert "LEAK_CHECK_WRONG_TOKEN" not in raw_audit, "Wrong token leaked into audit log!"
        assert "SECRET_PARAM_SHOULD_NOT_APPEAR" not in raw_audit, "CDP params leaked into audit log!"
        records = [json.loads(line) for line in raw_audit.splitlines() if line.strip()]
        assert len(records) >= 5, records
        for rec in records:
            assert ISO_MS_RE.match(rec.get("ts", "")), f"[{name}] bad ts precision: {rec}"
        events = {rec["event"] for rec in records}
        for required in ("startup", "http", "ws_open", "ws_close", "cdp_request", "cdp_blocked", "cdp_rewrite"):
            assert required in events, f"[{name}] missing audit event {required}: {events}"
    finally:
        terminate_proc(proc)


def run_suite_for(name, base_cmd, tmpdir):
    print(f"=== Regression: {name} ===", flush=True)
    # 1. 严格 Sec-WebSocket-Accept 校验
    test_bad_upstream_accept(name, base_cmd, tmpdir)

    mock_port = free_port()
    mock_proc = start_mock(mock_port)
    port_file = tmpdir / f"DevToolsActivePort_{name}"
    port_file.write_text(f"{mock_port}\n/devtools/browser/mock-uuid\n", encoding="utf-8")

    try:
        # 2. 默认开放模式（不设 token）+ GET / 鉴权状态与传参提示
        test_open_mode_default(name, base_cmd, port_file)

        # 2b. 上游 HTTP 全 404（Edge 远程调试通道）时 /json/version 本地合成
        test_synthesized_json_version(name, base_cmd, tmpdir)

        # 3. --no-focus + --log 审计 + 并发压测（显式开启 token）
        test_no_focus_and_audit_and_stress(name, base_cmd, port_file, tmpdir)

        # 3. 完整 ws_smoke（含安全门禁、chunked/413/400、Browser.close、深层 JSON、竞态清理、autoAttach、1002/1009、上游断开）
        #    cpp 实现在上游断开后自动重连（reconnect=True），python/node 参考实现仍退出
        listen_port = free_port()
        env = dict(os.environ)
        env["CDP_DEVTOOLS_PORT_FILE"] = str(port_file)
        env["CDP_DAEMON_TOKEN"] = TOKEN
        env["CDP_CONNECT_TIMEOUT"] = "10"
        daemon_proc = subprocess.Popen(
            base_cmd + ["--port", str(listen_port)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        try:
            wait_http_ready(listen_port, token=TOKEN, timeout=15.0)
            ws_smoke.AUTH_TOKEN = TOKEN
            reconnect = (name == "cpp")
            ws_smoke.run(listen_port, reconnect=reconnect)
            if reconnect:
                # ws_smoke 末尾触发 Mock.closeUpstream：cpp daemon 必须自动重连、进程仍存活
                time.sleep(0.5)
                assert daemon_proc.poll() is None, \
                    f"[{name}] daemon exited after upstream close (rc={daemon_proc.poll()})"
            else:
                # ws_smoke 末尾会触发 Mock.closeUpstream，确认 daemon 确实以非 0 退出
                rc = daemon_proc.wait(timeout=8)
                assert rc != 0, f"[{name}] expected non-zero exit after upstream close, got {rc}"
        finally:
            if daemon_proc.poll() is None:
                terminate_proc(daemon_proc)
    finally:
        terminate_proc(mock_proc)
    print(f"=== Regression: {name} PASSED ===", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="+", choices=["python", "node", "cpp"],
                    default=["python", "node", "cpp"])
    ap.add_argument("--cpp-bin", default=None, help="已编译的 C++ 可执行文件路径（未指定时自动用 g++ 编译）")
    args = ap.parse_args()

    with tempfile.TemporaryDirectory(prefix="edge_cdp_reg_") as td:
        tmpdir = Path(td)
        cmds = {}
        if "python" in args.only:
            cmds["python"] = [sys.executable, str(ROOT / "python" / "cdp_daemon.py")]
        if "node" in args.only:
            cmds["node"] = ["node", str(ROOT / "node" / "cdp-daemon.mjs")]
        if "cpp" in args.only:
            if args.cpp_bin:
                cpp_bin = Path(args.cpp_bin).resolve()
            else:
                cpp_bin = tmpdir / ("edge-cdp-daemon-cpp.exe" if sys.platform == "win32" else "edge-cdp-daemon-cpp")
                compile_cmd = [
                    "g++", "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror", "-pthread",
                    "-o", str(cpp_bin), str(ROOT / "cpp" / "cdp_daemon.cpp"),
                ]
                if sys.platform == "win32":
                    compile_cmd += ["-lws2_32", "-lbcrypt"]
                subprocess.run(compile_cmd, check=True)
            cmds["cpp"] = [str(cpp_bin)]

        for name in args.only:
            run_suite_for(name, cmds[name], tmpdir)


if __name__ == "__main__":
    main()
