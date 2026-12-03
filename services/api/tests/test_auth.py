from typing import Any


def test_every_route_but_login_requires_a_session(env: Any) -> None:
    paths = env.public_app.openapi()["paths"]
    assert len(paths) >= 8
    for path, ops in paths.items():
        if path == "/api/auth/login":
            continue
        url = path.replace("{uuid}", env.UUID).replace("{scenario_id}", "billing-dispute")
        for method in ops:
            r = env.public.request(method.upper(), url, headers={"Origin": env.ORIGIN})
            assert r.status_code == 401, (method, path, r.status_code)


def test_internal_routes_and_docs_are_not_public(env: Any) -> None:
    env.login()
    for path in ("/internal/events", "/docs", "/redoc", "/openapi.json"):
        assert env.public.post(path, json={}).status_code == 404
        assert env.public.get(path).status_code == 404


def test_login_sets_secure_cookie(env: Any) -> None:
    r = env.public.post("/api/auth/login", json={"password": env.PASSWORD}, headers={"Origin": env.ORIGIN})
    cookie = r.headers["set-cookie"].lower()
    assert cookie.startswith("__host-session=")
    for flag in ("httponly", "secure", "samesite=strict", "path=/"):
        assert flag in cookie
    assert env.public.get("/api/auth/session").json() == {"csrf_token": r.json()["csrf_token"]}


def test_login_refuses_bad_password_and_foreign_origin(env: Any) -> None:
    def post(password: str, origin: str | None) -> int:
        headers = {"Origin": origin} if origin else {}
        return int(
            env.public.post("/api/auth/login", json={"password": password}, headers=headers).status_code
        )

    assert post("nope", env.ORIGIN) == 401
    assert post(env.PASSWORD, "https://evil.example") == 403
    assert post(env.PASSWORD, None) == 403


def test_validation_errors_do_not_echo_input(env: Any) -> None:
    r = env.public.post(
        "/api/auth/login", json={"password": ["hunter2-secret"]}, headers={"Origin": env.ORIGIN}
    )
    assert r.status_code == 422
    assert "hunter2" not in r.text


def test_login_is_rate_limited_per_client(env: Any) -> None:
    def post(password: str, ip: str) -> int:
        headers = {"Origin": env.ORIGIN, "X-Forwarded-For": f"6.6.6.6, {ip}"}
        return int(
            env.public.post("/api/auth/login", json={"password": password}, headers=headers).status_code
        )

    assert [post("bad", "10.0.0.1") for _ in range(5)] == [401] * 5
    assert post(env.PASSWORD, "10.0.0.1") == 429
    assert post(env.PASSWORD, "10.0.0.2") == 200
    env.clock.now += 61
    assert post(env.PASSWORD, "10.0.0.1") == 200


def test_session_idle_and_absolute_timeout(env: Any) -> None:
    env.login()
    env.clock.now += 14 * 60
    assert env.public.get("/api/calls").status_code == 200
    env.clock.now += 16 * 60
    assert env.public.get("/api/calls").status_code == 401

    env.login()
    for _ in range(80):
        env.clock.now += 10 * 60
        env.public.get("/api/calls")
    assert env.public.get("/api/calls").status_code == 401


def test_state_changes_need_csrf_and_origin(env: Any) -> None:
    csrf = env.login()
    url = "/api/scenarios/billing-dispute/run"
    assert env.public.post(url, headers={"Origin": env.ORIGIN}).status_code == 403
    assert env.public.post(url, headers={"Origin": env.ORIGIN, "X-CSRF-Token": "x"}).status_code == 403
    bad = {"Origin": "https://evil.example", "X-CSRF-Token": csrf}
    assert env.public.post(url, headers=bad).status_code == 403
    assert env.ran == []
    r = env.public.post(url, headers={"Origin": env.ORIGIN, "X-CSRF-Token": csrf})
    assert (r.status_code, r.json()) == (200, {"call_uuid": env.UUID})


def test_logout_revokes_the_session(env: Any) -> None:
    csrf = env.login()
    cookie = env.public.cookies["__Host-session"]
    r = env.public.post("/api/auth/logout", headers={"Origin": env.ORIGIN, "X-CSRF-Token": csrf})
    assert r.status_code == 204
    env.public.cookies.set("__Host-session", cookie)
    assert env.public.get("/api/calls").status_code == 401


def test_security_headers_on_every_response(env: Any) -> None:
    for r in (env.public.get("/api/calls"), env.public.get("/nope")):
        h = r.headers
        assert "default-src 'none'" in h["content-security-policy"]
        assert "frame-ancestors 'none'" in h["content-security-policy"]
        assert h["x-content-type-options"] == "nosniff"
        assert h["referrer-policy"] == "no-referrer"
        assert h["strict-transport-security"].startswith("max-age=")
        assert h["cache-control"] == "no-store"
        assert "access-control-allow-origin" not in h


def test_oversized_bodies_are_refused(env: Any) -> None:
    big = b'{"password":"' + b"a" * 200_000 + b'"}'
    headers = {"Origin": env.ORIGIN, "Content-Type": "application/json"}
    assert env.public.post("/api/auth/login", content=big, headers=headers).status_code == 413
    chunks = (big[i : i + 4096] for i in range(0, len(big), 4096))
    assert env.public.post("/api/auth/login", content=chunks, headers=headers).status_code == 413
    assert env.internal.post("/internal/events", content=big, headers=headers).status_code == 413


def test_login_has_a_global_cap_across_client_addresses(env: Any) -> None:
    def post(password: str, ip: str) -> int:
        headers = {"Origin": env.ORIGIN, "X-Forwarded-For": ip}
        r = env.public.post("/api/auth/login", json={"password": password}, headers=headers)
        return int(r.status_code)

    assert [post("bad", f"10.0.{i}.1") for i in range(30)] == [401] * 30
    assert post("bad", "10.9.9.9") == 429
    assert post(env.PASSWORD, "10.9.9.8") == 429
    env.clock.now += 61
    assert post(env.PASSWORD, "10.9.9.8") == 200


def test_automatic_requests_do_not_extend_the_session(env: Any) -> None:
    env.login()
    env.clock.now += 10 * 60
    assert env.public.get("/api/calls", headers={"X-Auto-Request": "1"}).status_code == 200
    env.clock.now += 6 * 60
    assert env.public.get("/api/calls").status_code == 401


def test_audio_requests_do_not_extend_the_session(env: Any) -> None:
    env.login()
    env.clock.now += 10 * 60
    assert env.public.get(f"/api/calls/{env.UUID}/audio").status_code == 404
    env.clock.now += 6 * 60
    assert env.public.get("/api/calls").status_code == 401


def test_logging_in_again_revokes_the_old_session(env: Any) -> None:
    env.login()
    old = env.public.cookies["__Host-session"]
    env.login()
    assert env.public.get("/api/calls").status_code == 200
    env.public.cookies.clear()
    r = env.public.get("/api/calls", headers={"Cookie": f"__Host-session={old}"})
    assert r.status_code == 401
