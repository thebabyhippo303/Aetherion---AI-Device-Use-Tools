# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""One call to an OpenAI-compatible chat-completions endpoint, with urllib only."""
import http.client
import json
import time
import urllib.error
import urllib.request

RETRY_STATUS = (429, 502, 503, 504)
ATTEMPTS = 3


class ChatError(Exception):
    """The endpoint could not be used, or its reply was not a chat completion."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None   # urllib would carry the Authorization header on to wherever the redirect points


class Chat:
    def __init__(self, endpoint, model, key="", timeout=600, extra=None):
        url = endpoint.rstrip("/")
        self.url = url if url.endswith("/chat/completions") else url + "/chat/completions"
        if not self.url.lower().startswith(("http://", "https://")):
            raise ChatError("the endpoint must be an http:// or https:// URL")
        self.model, self.key, self.timeout, self.extra = model, key, timeout, extra or {}
        self.opener = urllib.request.build_opener(_NoRedirect)

    def redact(self, text):
        return text.replace(self.key, "[key]") if len(self.key) >= 6 else text

    def complete(self, messages, tools):
        """(message, finish_reason) of the first choice."""
        body = {**self.extra, "model": self.model, "messages": messages, "tools": tools, "stream": False}
        headers = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "aetherion-runner"}
        if self.key:
            headers["Authorization"] = "Bearer " + self.key
        data = json.dumps(body).encode()
        for attempt in range(1, ATTEMPTS + 1):
            try:
                request = urllib.request.Request(self.url, data=data, headers=headers, method="POST")
                with self.opener.open(request, timeout=self.timeout) as response:
                    reply = json.loads(response.read())
                break
            except urllib.error.HTTPError as exc:
                if exc.code in RETRY_STATUS and attempt < ATTEMPTS:
                    try:
                        wait = float(exc.headers.get("Retry-After", ""))
                    except ValueError:
                        wait = 2.0 * attempt
                    time.sleep(max(0.0, min(wait, 30.0)))
                    continue
                try:
                    detail = self.redact(exc.read(100_000).decode(errors="replace"))[:1000]   # redact before cutting
                except (OSError, http.client.HTTPException):
                    detail = ""
                raise ChatError(f"the endpoint answered HTTP {exc.code}: {detail}") from None
            except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
                raise ChatError(self.redact(f"the endpoint could not be reached: {getattr(exc, 'reason', exc)}")) from None
            except ValueError:
                raise ChatError("the endpoint's reply is not JSON") from None
        try:
            choice = reply["choices"][0]
            message = choice["message"]
            message.get   # an object, not a string or a list
        except (KeyError, IndexError, TypeError, AttributeError):
            raise ChatError("unexpected reply from the endpoint: " + self.redact(json.dumps(reply))[:500]) from None
        return message, choice.get("finish_reason")
