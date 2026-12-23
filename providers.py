"""Network adapters for local, personal use."""
import base64
import hashlib
import json
import secrets
import subprocess
import time
import urllib.parse as url
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.request import Request, urlopen

import jwt

AUTH = "https://auth.openai.com"
API = "https://api.openai.com/v1"
GOOGLE = "https://generativelanguage.googleapis.com/v1beta"
SCOPE = "chatgpt.tokens.use.direct"
USAGE = "https://chatgpt.com/settings/usage"


class Problem(Exception):
    """Only fixed, user-safe messages."""


class Limit(Problem):
    pass


def request(endpoint, body=None, headers=None, form=False, timeout=150):
    data = None
    h = dict(headers or {})
    if body is not None:
        data = (url.urlencode(body) if form else json.dumps(body)).encode()
        h["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
    return urlopen(Request(endpoint, data, h), timeout=timeout)


def get_json(*args, **kwargs):
    with request(*args, **kwargs) as response:
        return json.load(response)


def grant(client, **params):
    return get_json(AUTH + "/api/accounts/oauth/token",
                    dict(client_id=client, resource=API, **params), form=True)


def credentials(tokens, old=None):
    old = old or {}
    scopes = tokens.get("scope", old.get("scope", ""))
    if not {SCOPE, "resource.invoke"}.issubset(scopes.split()):
        raise Problem("Доступ к плану ChatGPT не предоставлен.")
    return {**old, **tokens, "scope": scopes,
            "expires": time.time() + int(tokens["expires_in"])}


def login(db, name, save):
    old = db["accounts"].get(name, {})
    if old and old["kind"] != "gpt":
        raise Problem("Имя уже занято.")
    host = db.setdefault("host", uuid.uuid4().urn)
    save()
    state, nonce, verifier = [secrets.token_urlsafe(48) for _ in range(3)]
    result = {}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            path = url.urlsplit(self.path)
            fields = dict(url.parse_qsl(path.query))
            if path.path != "/auth/callback" or fields.get("state") != state:
                self.send_error(400)
                return
            result.update(fields)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b"Return to AiHab in Termux to check sign-in.")

    with HTTPServer(("127.0.0.1", 0), Callback) as server:
        redirect = f"http://127.0.0.1:{server.server_port}/auth/callback"
        args = dict(client_id=old.get("client", "dynamic_agent_client"),
                    ext_agent_host_id=host, response_type="code", redirect_uri=redirect,
                    scope="openid profile email offline_access resource.invoke " + SCOPE,
                    resource=API, state=state, nonce=nonce, code_challenge_method="S256",
                    code_challenge=base64.urlsafe_b64encode(
                        hashlib.sha256(verifier.encode()).digest()).decode().rstrip("="))
        if not old:
            args["agent_name_hint"] = "AiHab"
        address = AUTH + "/api/accounts/authorize?" + url.urlencode(args)
        print("Войти с ChatGPT. Выбери нужный аккаунт в браузере.")
        try:
            subprocess.run(["termux-open-url", address], check=True)
        except (OSError, subprocess.SubprocessError):
            print("Открой на этом устройстве:", address)
        server.timeout = 2
        end = time.monotonic() + 300
        while not result and time.monotonic() < end:
            server.handle_request()
    client = result.get("client_id", old.get("client"))
    if not client or client == "dynamic_agent_client" or not result.get("code"):
        raise Problem("Вход не завершён. Проверь доступность подключения и согласие.")
    if old and client != old["client"]:
        raise Problem("Регистрация не совпадает.")
    tokens = grant(client, grant_type="authorization_code", code=result["code"],
                   code_verifier=verifier, redirect_uri=redirect)
    discovery = get_json(AUTH + "/.well-known/openid-configuration")
    keys = jwt.PyJWKClient(discovery["jwks_uri"])
    identity = tokens["id_token"]
    claims = jwt.decode(identity, keys.get_signing_key_from_jwt(identity).key,
                        algorithms=["RS256", "ES256"], audience=client, issuer=AUTH,
                        options={"require": ["exp", "sub", "nonce"]})
    if claims["nonce"] != nonce or old and claims["sub"] != old["sub"]:
        raise Problem("Проверка личности не пройдена.")
    db["accounts"][name] = dict(kind="gpt", client=client, sub=claims["sub"],
                                tokens=credentials(tokens))
    save()
    print("Подключён", name, claims.get("email", ""))


def headers(account, save):
    if account["kind"] == "gem":
        return {"x-goog-api-key": account["key"]}
    t = account["tokens"]
    if time.time() >= t["expires"] - 90:
        fresh = grant(account["client"], grant_type="refresh_token",
                      refresh_token=t["refresh_token"])
        t = account["tokens"] = credentials(fresh, t)
        save()
    return {"Authorization": "Bearer " + t["access_token"]}


def models(account, save):
    h = headers(account, save)
    if account["kind"] == "gem":
        items = get_json(GOOGLE + "/models?pageSize=1000", headers=h)["models"]
        return [m["name"].split("/")[-1] for m in items
                if m["name"].startswith("models/gemini-")
                and "generateContent" in m.get("supportedGenerationMethods", [])]
    items = get_json(API + "/models", headers=h)["models"]
    return [m["slug"] for m in items if m.get("visibility") == "list"]


def stream(lines):
    pieces = []
    for line in lines:
        if not line.startswith(b"data:"):
            continue
        data = line[5:].strip()
        if data == b"[DONE]":
            break
        event = json.loads(data)
        kind = event.get("type")
        response = event.get("response") or {}
        if kind == "response.output_text.delta":
            pieces.append(event["delta"])
        if kind == "response.completed":
            full = "".join(c["text"] for item in response.get("output", [])
                           for c in item.get("content", []) if c.get("type") == "output_text")
            return full or "".join(pieces)
        if kind in ("response.failed", "error", "response.incomplete"):
            error = response.get("error") or event.get("error") or event
            if error.get("code") in ("subscription_sharing_usage_limit_exceeded",
                                     "subscription_sharing_usage_unavailable",
                                     "rate_limit_exceeded"):
                raise Limit("Ограничение плана или частоты запросов")
            raise Problem("Ответ не завершён. Проверь модель и размер контекста.")
    raise Problem("Поток оборвался. Ответ не записан.")


def ask(account, history, save):
    h = headers(account, save)
    model = account["model"]
    if account["kind"] == "gem":
        contents = [{"role": "model" if m["role"] == "assistant" else "user",
                     "parts": [{"text": m["content"]}]} for m in history]
        result = get_json(GOOGLE + "/models/" + url.quote(model, safe="") + ":generateContent",
                          {"contents": contents}, h)
        candidates = result.get("candidates") or [{}]
        return "".join(p.get("text", "") for p in candidates[0].get("content", {}).get("parts", [])
                       if not p.get("thought"))
    with request(API + "/responses", dict(model=model, input=history, stream=True, store=False,
                                          instructions="Отвечай на языке пользователя."), h) as r:
        return stream(r)
