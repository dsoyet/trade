"""Independent OIDC reviewer factory. No default route, listener or production mount."""

import base64
from contextlib import closing
import hashlib
from html import escape
import re
import secrets
from time import time
from urllib.parse import parse_qs, urlencode
import httpx
from .strategy_review import snapshot, fingerprint, decide
from .strategy_protocol import require


def create(engine, issuer, origin, client, back, transport=None):
    import jwt
    from fastapi import FastAPI, HTTPException, Request
    from fastapi.responses import HTMLResponse, RedirectResponse

    require(
        origin.startswith("https://")
        and issuer.startswith("https://")
        and back.startswith("https://")
        and httpx.URL(origin).host != httpx.URL(back).host
        and engine.cfg.get("review_subject"),
        "REVIEW_ORIGIN",
    )
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    sessions = {}
    cookie = "__Host-strategy-review"
    callback = origin + "/callback"

    def session(response, **data):
        for key in list(sessions):
            if sessions[key]["end"] < time():
                sessions.pop(key, None)
        if len(sessions) >= 512:
            raise HTTPException(429)
        key = secrets.token_urlsafe(32)
        sessions[key] = dict(data, end=time() + 300)
        response.set_cookie(
            cookie,
            key,
            secure=True,
            httponly=True,
            samesite="lax",
            max_age=300,
            path="/",
        )
        return response

    def consume(request, kind):
        data = sessions.pop(request.cookies.get(cookie, ""), None)
        if not data or data["end"] <= time() or data["kind"] != kind:
            raise HTTPException(403)
        return data

    @app.middleware("http")
    async def protect(request, call_next):
        response = await call_next(request)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "Referrer-Policy": "strict-origin",
                "X-Frame-Options": "DENY",
                "Content-Security-Policy": "default-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'; style-src 'unsafe-inline'",
            }
        )
        return response

    @app.get("/review/{run}")
    async def login(run: str):
        if not re.fullmatch("[a-f0-9]{32}", run):
            raise HTTPException(404)
        state, nonce, secret = [secrets.token_urlsafe(36) for _ in range(3)]
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest())
            .decode()
            .rstrip("=")
        )
        url = (
            issuer
            + "/api/oidc/authorization?"
            + urlencode(
                dict(
                    client_id=client,
                    redirect_uri=callback,
                    scope="openid profile",
                    response_type="code",
                    max_age=300,
                    state=state,
                    nonce=nonce,
                    code_challenge=challenge,
                    code_challenge_method="S256",
                )
            )
        )
        return session(
            RedirectResponse(url, 303),
            kind="login",
            run=run,
            state=state,
            nonce=nonce,
            secret=secret,
        )

    @app.get("/callback")
    async def authenticated(request: Request, state: str, code: str):
        login = consume(request, "login")
        if not code or not secrets.compare_digest(login["state"], state):
            raise HTTPException(403)
        try:
            async with httpx.AsyncClient(
                timeout=10, trust_env=False, transport=transport
            ) as http:
                token = (
                    (
                        await http.post(
                            issuer + "/api/oidc/token",
                            data=dict(
                                client_id=client,
                                code=code,
                                code_verifier=login["secret"],
                                redirect_uri=callback,
                                grant_type="authorization_code",
                            ),
                        )
                    )
                    .raise_for_status()
                    .json()["id_token"]
                )
                keys = (
                    (await http.get(issuer + "/jwks.json"))
                    .raise_for_status()
                    .json()["keys"]
                )
            kid = jwt.get_unverified_header(token)["kid"]
            (key,) = [jwt.PyJWK.from_dict(k).key for k in keys if k["kid"] == kid]
            claims = jwt.decode(
                token,
                key,
                issuer=issuer,
                audience=client,
                algorithms=["RS256"],
                options={
                    "strict_aud": True,
                    "require": ["sub", "iat", "exp", "nonce", "auth_time", "amr"],
                },
            )
            require(
                claims["sub"] == engine.cfg["review_subject"]
                and claims.get("azp", client) == client
                and claims["nonce"] == login["nonce"]
                and type(claims["auth_time"]) is int
                and 0 <= time() - claims["auth_time"] < 300
                and isinstance(claims["amr"], list)
                and "pwd" in claims["amr"]
                and bool({"otp", "hwk", "swk"} & set(claims["amr"])),
                "AUTH",
            )
            with closing(engine.connect()) as db:
                row = snapshot(db, login["run"])
            require(row["review"]["audience"] == engine.cfg["audience"], "REGION")
        except (
            ValueError,
            TypeError,
            KeyError,
            httpx.HTTPError,
            PermissionError,
            jwt.PyJWTError,
        ):
            raise HTTPException(403) from None
        review = row["review"]
        doc = row["document"]
        scope = review["scope"]
        csrf = secrets.token_urlsafe(36)
        if row["revoked"] == 0 and row["expires"] > time():
            buttons = '<button name="action" value="revoke">撤销授权</button>'
        elif row["decision"] == "pending" and row["expires"] is None:
            buttons = '<label>授权有效期（分钟） <input type="number" min="1" step="1" required name="minutes"></label><button name="action" value="approve">授权并运行</button><button formnovalidate name="action" value="deny">拒绝</button>'
        else:
            raise HTTPException(409)

        def field(value):
            return escape(str(value))

        rules = "".join(
            f"<p>{field(s)} · {field(r['sides'])} · {field(r['types'])}<br>单笔 {field(r['max_volume'])} · 累计 {field(r['max_total_volume'])} · 限价 {field(r['limit_range'])}</p>"
            for s, r in scope["rules"].items()
        )
        page = f"""<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<style>body{{max-width:820px;margin:5vh auto;padding:20px;color:#24334c;font:16px/1.6 system-ui;overflow-wrap:anywhere}}button,input{{padding:10px;margin:6px;border:1px solid #ccd6e3;border-radius:8px}}button{{color:white;background:#306be8}}pre{{white-space:pre-wrap}}</style>
<h2>{field(doc["name"])} · {"恢复运行" if doc["resume"] else "全新启动"}</h2>
<p>区域 {field(review["audience"])} · {field(scope["gateway"])} · {field(scope["account"])}</p>
<p>实例 {field(review["instance"])} · {login["run"]}<br>源码版本 {review["version"]}<br>依赖 {review["dependencies"]}</p>
<p>合约 {field(scope["symbols"])} · 权限 {field(scope["permissions"])} · 撤销自身委托 {"允许" if "cancel" in scope["permissions"] else "禁止"}</p>{rules}
<details><summary>核对完整源码</summary><pre>{field(doc["source"])}</pre></details>
<p>范围内自动执行，无逐笔确认。停止或撤权不撤单、不平仓。</p>
<form method="post" action="/decision"><input type="hidden" name="csrf" value="{csrf}">{buttons}</form>"""
        return session(
            HTMLResponse(page),
            kind="review",
            csrf=csrf,
            subject=claims["sub"],
            until=min(claims["exp"], claims["auth_time"] + 300),
            run=login["run"],
            expected=fingerprint(row),
            instance=review["instance"],
        )

    @app.post("/decision")
    async def decision(request: Request):
        if (
            request.headers.get("origin") != origin
            or request.headers.get("content-type", "").split(";")[0]
            != "application/x-www-form-urlencoded"
        ):
            raise HTTPException(403)
        data = consume(request, "review")
        try:
            raw = await request.body()
            require(len(raw) < 2048 and time() < data["until"], "EXPIRED")
            form = parse_qs(raw.decode(), strict_parsing=True, max_num_fields=3)
            require(
                all(len(v) == 1 for v in form.values())
                and form["csrf"] == [data["csrf"]],
                "CSRF",
            )
            action = form["action"][0]
            expires = None
            if action == "approve":
                minutes = form["minutes"][0]
                require(re.fullmatch("[1-9][0-9]*", minutes), "DURATION")
                expires = int(time()) + 60 * int(minutes)
                require(expires < 2**63, "DURATION")
            decide(
                engine, data["subject"], data["run"], data["expected"], action, expires
            )
        except (ValueError, TypeError, KeyError, PermissionError):
            raise HTTPException(403) from None
        # A cross-origin 303 after POST is blocked by Chromium's form-action self.
        # Commit a local response, then navigate with GET to the fixed Manager.
        target = escape(back + "#" + data["instance"])
        return HTMLResponse(
            f'<meta charset="utf-8"><meta http-equiv="refresh" content="0;url={target}"><a href="{target}">返回策略</a>'
        )

    return app
