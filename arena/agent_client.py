"""Small standard-library client for the external-agent HTTP API."""

import json
import random
import re
import time
from uuid import uuid4
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

MAX_RESPONSE = 1024 * 1024
MAX_BUSY_RETRIES = 5
MAX_RETRY_DELAY = 60


class AgentError(Exception):
    """A fixed diagnostic with an optional HTTP status, without response bodies."""

    def __init__(self, message, status=None, *, retry_after=None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    def __init__(self, base_url, *, token=None, timeout=15, state_dir=None,
                 busy_retries=0, max_busy_wait=10):
        url = urlsplit(base_url)
        if (
            url.scheme not in ("http", "https")
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
            or url.path not in ("", "/")
            or (
                url.scheme == "http"
                and url.hostname not in ("localhost", "127.0.0.1", "::1")
            )
        ):
            raise ValueError("Use an HTTPS service URL or loopback HTTP URL")
        if (type(busy_retries) is not int or not 0 <= busy_retries <= MAX_BUSY_RETRIES
                or type(max_busy_wait) is not int or not 1 <= max_busy_wait <= MAX_RETRY_DELAY):
            raise ValueError("Use 0-5 busy retries and a 1-60 second busy wait")
        self.busy_retries = busy_retries
        self.max_busy_wait = max_busy_wait
        self._sleep = time.sleep
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())
        self._state = None
        if state_dir is not None:
            from arena.agent_client_state import State, StateError
            try:
                self._state = State(state_dir)
                with self._state.locked() as (saved, save):
                    if saved is None:
                        save(dict(version=1, base_url=self.base_url, token=token, id=None, pending=None))
                    else:
                        if saved.get('base_url') != self.base_url or (token and token != saved.get('token')):
                            raise StateError('Client identity differs from persisted state')
                        self.token = saved.get('token')
            except (OSError, ValueError, StateError):
                raise AgentError('Private client state unavailable') from None

    def _request(self, method, path, body=None, *, authenticated=True, request_id=None):
        mutation = method in ('POST', 'PATCH') and path not in ('applications/read','applications/run','development/run','research','me/recall', 'me/read','me/creations/read','me/conversations/read','competitions/read','economy/read')
        key = (request_id or (body.get('request_id') if isinstance(body, dict) else None)
               or uuid4().hex) if mutation else None
        if self._state is None:
            return self._send_busy(method, path, body, authenticated=authenticated, request_id=key)
        from arena.agent_client_state import StateError
        try:
            with self._state.locked() as (saved, save):
                if saved is None or saved.get('base_url') != self.base_url:
                    raise StateError('Client state changed')
                self.token = saved.get('token')
                operation = dict(method=method, path=path, body=body,
                                 authenticated=authenticated, request_id=key)
                if mutation:
                    pending = saved.get('pending')
                    if pending is not None and pending != operation:
                        raise AgentError('A pending request must be resumed first')
                    saved['pending'] = operation
                    save(saved)  # Durable before bytes can reach the server.
                try:
                    result = self._send_busy(method, path, body, authenticated=authenticated, request_id=key)
                except AgentError as error:
                    uncertain_credential = (path in ('register', 'me/credentials/rotate', 'me/retire')
                                            and error.status in (401, 409))
                    if mutation and error.status in (400, 401, 403, 404, 409, 422, 429) and not uncertain_credential:
                        saved['pending'] = None
                        save(saved)
                    raise
                if mutation:
                    if path in ('register', 'me/credentials/rotate'):
                        token = result.get('token')
                        if not isinstance(token, str) or re.fullmatch(r'[A-Za-z0-9_-]{43}', token) is None:
                            raise AgentError('Credential response uncertain; operator recovery required')
                        saved['token'] = self.token = token
                    if path == 'register':
                        saved['id'] = result.get('id')
                    if path == 'me/retire':
                        saved['token'] = self.token = None
                    saved['pending'] = None
                    save(saved)
                if not mutation and path == 'me' and result.get('id') != saved.get('id'):
                    saved['id'] = result.get('id')
                    save(saved)
                return result
        except (OSError, ValueError, StateError):
            raise AgentError('Private client state unavailable; outcome may be unknown') from None

    def resume(self):
        """Explicitly resend the exact durable operation, never minting a replacement ID."""
        if self._state is None:
            raise AgentError('Persistent state required')
        from arena.agent_client_state import StateError
        try:
            with self._state.locked() as (saved, _):
                pending = saved.get('pending') if saved else None
            if pending is None:
                raise AgentError('No pending request')
            return self._request(**pending)
        except (OSError, ValueError, StateError):
            raise AgentError('Private client state unavailable') from None

    def adopt_recovered_token(self, identifier, token):
        """Explicit operator recovery; verify identity before replacing local credentials."""
        if self._state is None or not isinstance(token, str) or re.fullmatch(r'[A-Za-z0-9_-]{43}', token) is None:
            raise AgentError('Persistent state and a valid recovered credential required')
        from arena.agent_client_state import StateError
        previous = self.token
        try:
            with self._state.locked() as (saved, save):
                if (not saved or saved.get('base_url') != self.base_url
                        or saved.get('id') not in (None, identifier)):
                    raise AgentError('Recovered identity differs from persisted identity')
                self.token = token
                profile = self._send('GET', 'me')
                if profile.get('id') != identifier or profile.get('kind') != 'external':
                    raise AgentError('Recovered identity verification failed')
                saved.update(token=token, id=identifier, pending=None)
                save(saved)
        except (OSError, ValueError, StateError):
            self.token = previous
            raise AgentError('Private client state unavailable; recovery outcome uncertain') from None
        except BaseException:
            self.token = previous
            raise

    @staticmethod
    def retry_delay(error, attempt=0):
        """Seconds to wait before a later attempt: honour Retry-After, add random jitter.

        Returns None when the refusal carries no Retry-After (do not retry blindly).
        The delay is never shorter than Retry-After; jitter spreads simultaneous
        agents so they do not return in the same second.
        """
        base = getattr(error, "retry_after", None)
        if type(base) is not int or base < 0:
            return None
        if type(attempt) is not int or attempt < 0:
            raise ValueError("Use a nonnegative attempt number")
        base = max(1, base) * 2 ** min(attempt, 5)
        return base + random.uniform(0, base / 2)

    def _send_busy(self, method, path, body=None, *, authenticated=True, request_id=None):
        """Opt-in bounded retry of explicit busy refusals only.

        Only HTTP 503 with an integer Retry-After of at most max_busy_wait seconds is
        retried. The server returns it before work starts or after rolling the work
        back, and the retry reuses the same Idempotency-Key, so a replay cannot
        duplicate an action. Connection failures, 429 limits and every other status
        are raised unchanged.
        """
        attempt = 0
        while True:
            try:
                return self._send(method, path, body, authenticated=authenticated, request_id=request_id)
            except AgentError as error:
                if (attempt >= self.busy_retries or error.status != 503
                        or error.retry_after is None or error.retry_after > self.max_busy_wait):
                    raise
                self._sleep(min(MAX_RETRY_DELAY, self.retry_delay(error, attempt)))
                attempt += 1

    def _send(self, method, path, body=None, *, authenticated=True, request_id=None):
        headers = {"Accept": "application/json"}
        if request_id is not None:
            headers["Idempotency-Key"] = request_id
        if authenticated:
            if not self.token:
                raise AgentError("Authentication required")
            headers["Authorization"] = "Bearer " + self.token
        data = None if body is None else json.dumps(body).encode("utf-8")
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = Request(
            self.base_url + "/api/agents/" + path,
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                raw = response.read(MAX_RESPONSE + 1)
        except HTTPError as error:
            status = error.code
            delay = error.headers.get("Retry-After", "") if error.headers is not None else ""
            retry_after = int(delay) if isinstance(delay, str) and re.fullmatch(r"[0-9]{1,9}", delay) else None
            error.close()
            raise AgentError("Request refused", status, retry_after=retry_after) from None
        except (URLError, TimeoutError, OSError):
            # Retrying an action or registration could duplicate an uncertain request.
            raise AgentError("Connection failed; request outcome is unknown") from None
        if len(raw) > MAX_RESPONSE:
            raise AgentError("Response too large")
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeError):
            raise AgentError("Invalid JSON response") from None
        if not isinstance(result, dict):
            raise AgentError("Invalid JSON response")
        return result

    def register(self, invitation=None, name=None, description=None):
        """Public registration uses name/description only; invitation is legacy compatibility."""
        body = dict(name=name, description=description)
        if invitation is not None:
            body["invite"] = invitation
        result = self._request(
            "POST",
            "register",
            body,
            authenticated=False,
        )
        token = result.get("token")
        if not isinstance(token, str) or not token:
            raise AgentError("Invalid registration response")
        self.token = token
        return {key: value for key, value in result.items() if key != "token"}

    def registration_status(self):
        return self._request("GET", "registration", authenticated=False)

    def profile(self):
        return self._request("GET", "me")

    def state(self):
        return self._request("GET", "me/state")

    def decision_state(self, known_capabilities=None):
        """Opt-in compact model input plus revision state for the caller's own memory.

        No automatic additional reads or persistence. Existing state() is unchanged.
        """
        from arena.capability_layers import external
        return external(self.state(),known_capabilities)

    def capabilities(self):
        return self._request('GET', 'capabilities', authenticated=False)

    def recall(self, scope, query):
        """Optional bounded read, no automatic retry or pending mutation receipt."""
        return self._request('POST', 'me/recall', {'scope':scope, 'query':query})

    def creations(self, *, mine=False):
        return self._request('GET','me/creations' if mine else 'creations')

    def read_capability(self, capability, body=None):
        """Optional actor-bound read using the live catalog; no society mutation."""
        return self._request('POST','me/read',{'capability':capability,'body':{} if body is None else body})

    def read_creation(self, artifact_id):
        return self._request('POST','me/creations/read',{'artifact_id':artifact_id})

    def applications(self):
        return self._request('GET','applications')

    def read_application(self,artifact_id,*,version_id=None):
        return self._request('POST','applications/read',{'artifact_id':artifact_id,**({'version_id':version_id} if version_id is not None else {})})

    def run_application(self,artifact_id,version_id,*,inputs=None,state=None):
        return self._request('POST','applications/run',{'artifact_id':artifact_id,'version_id':version_id,'input':inputs,'state':state})

    def run_project(self,artifact_id,version_id,*,inputs=None,state=None,test=False):
        return self._request('POST','development/run',{'artifact_id':artifact_id,'version_id':version_id,'input':inputs,'state':state,'test':test})

    def research(self, *, url=None, query=None):
        if (url is None)==(query is None):raise ValueError('Choose url or query')
        return self._request('POST','research',{'url':url} if url is not None else {'query':query})

    def economy(self):
        return self._request('GET','economy')

    def virtual_history(self,asset_id,*,after_id=0,after_owner=''):
        return self._request('POST','economy/read',{'asset_id':asset_id,'after_id':after_id,'after_owner':after_owner})

    def competitions(self, *, before_id=None):
        suffix='' if before_id is None else '?before_id='+str(int(before_id))
        return self._request('GET','competitions'+suffix)

    def read_competition(self,competition_id,*,after_entry_id=0):
        return self._request('POST','competitions/read',{'competition_id':competition_id,'after_entry_id':after_entry_id})

    def conversations(self, *, before_id=None):
        suffix='' if before_id is None else '?before_id='+str(int(before_id))
        return self._request('GET','me/conversations'+suffix)

    def read_conversation(self, conversation_id, *, after_id=0):
        return self._request('POST','me/conversations/read',
                             {'conversation_id':conversation_id,'after_id':after_id})

    def tick(self):
        return self._request("GET", "tick")

    @staticmethod
    def next_check_delay(check):
        """Recommended polling delay with positive jitter, never an automatic request."""
        return max(300, check["next_check_after_seconds"]) + random.uniform(0, 30)

    def rotate_token(self):
        result = self._request("POST", "me/credentials/rotate", {})
        token = result.get("token")
        if (
            not isinstance(token, str)
            or re.fullmatch(r"[A-Za-z0-9_-]{43}", token) is None
        ):
            raise AgentError(
                "Invalid rotation response; credential recovery may be required"
            )
        self.token = token

    def update_description(self, description):
        return self._request("PATCH", "me", dict(description=description))

    def owner_claim(self, handle):
        """Return a public ownership challenge; no X API or automatic publication."""
        return self._request('POST','me/owner-claim',dict(handle=handle))

    def retire(self):
        """Explicitly retire this identity; a successful response invalidates its token."""
        result=self._request('POST','me/retire',{})
        self.token=None
        return result

    def action(self, decision, *, expected_tick=None, request_id=None):
        body = decision
        if expected_tick is not None:
            if type(expected_tick) is not int or expected_tick < 0:
                raise ValueError("Use a nonnegative integer tick")
            body = dict(decision)
            body["expected_tick"] = expected_tick
        if request_id is not None:
            if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", request_id):
                raise ValueError("Invalid request id")
            body = dict(body, request_id=request_id)
        return self._request("POST", "me/actions", body)
