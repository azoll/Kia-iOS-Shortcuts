"""SMS recovery for the bridge's configured Kia account."""

from base64 import b64decode, b64encode
from dataclasses import dataclass
from hmac import compare_digest
import json
from secrets import token_urlsafe
from time import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from hyundai_kia_connect_api.ApiImpl import OTPRequest
from hyundai_kia_connect_api.const import OTP_NOTIFY_TYPE
from hyundai_kia_connect_api.exceptions import AuthenticationError

from kia_session import save_remembered_session


class CloudSessionStore:
    """Read and append versions of the Kia session secret as the runtime identity."""

    def __init__(self, project):
        self.url = f"https://secretmanager.googleapis.com/v1/projects/{project}/secrets/kia-session"

    def _request(self, path, data=None):
        metadata = Request(
            "http://metadata.google.internal/computeMetadata/v1/instance/"
            "service-accounts/default/token", headers={"Metadata-Flavor": "Google"},
        )
        with urlopen(metadata, timeout=5) as response:
            token = json.load(response)["access_token"]
        request = Request(self.url + path, data=data, headers={
            "Authorization": "Bearer " + token, "Content-Type": "application/json",
        })
        with urlopen(request, timeout=10) as response:
            return json.load(response)

    def read_record(self):
        try:
            result = self._request("/versions/latest:access")
        except HTTPError as error:
            if error.code == 404:
                return None
            raise
        return json.loads(b64decode(result["payload"]["data"], validate=True))

    def load(self):
        record = self.read_record()
        if record is None:
            return None
        return json.dumps(record.get("session", record))

    def checkpoint(self, state):
        # Preserve the enrolled account while a challenge is in progress.
        session = self.load()
        if not session:
            raise RecoveryError("Enroll the Kia account in Cloud Shell first.", 503)
        self.save(json.dumps({"session": json.loads(session), "recovery": state}))

    def restore(self):
        return (self.read_record() or {}).get("recovery")

    def save(self, session):
        data = json.dumps({"payload": {"data": b64encode(session.encode()).decode()}})
        self._request(":addVersion", data.encode())


class RecoveryError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


@dataclass
class Challenge:
    manager: object
    attempts: int = 0
    verified: bool = False


class SmsRecovery:
    """Keep one expiring Kia challenge under the app's command lock."""

    TTL = 300
    SEND_INTERVAL = 60
    ATTEMPTS = 3

    def __init__(self, origin, store):
        self.origin = origin
        self.store = store
        self.pending = None
        self.next_send = 0
        self.ticket = ""
        self.expires_at = 0

    def checkpoint(self):
        if not isinstance(self.store, CloudSessionStore):
            return
        state = {"ticket": self.ticket, "expires": self.expires_at, "next": self.next_send}
        if self.pending:
            client = self.pending.manager
            challenge = client.otp_request
            state.update(device=client.api.device_id, request=challenge.request_id,
                         key=challenge.otp_key, attempts=self.pending.attempts)
        self.store.checkpoint(state)

    def restore(self, make_manager):
        if not isinstance(self.store, CloudSessionStore):
            return
        state = self.store.restore()
        if not state:
            self.clear()
            return
        self.next_send = state["next"]
        if state["expires"] <= time():
            self.clear()
            return
        self.ticket = state["ticket"]
        self.expires_at = state["expires"]
        if "key" in state:
            client = make_manager()
            client.api.device_id = state["device"]
            client.otp_request = OTPRequest(state["request"], state["key"], False, True, None, None)
            self.pending = Challenge(client, state["attempts"])

    def link(self, make_manager=None):
        if not self.ticket:
            self.restore(make_manager)
        now = time()
        if now >= self.expires_at:
            self.ticket = token_urlsafe(32)
            self.expires_at = now + self.TTL
            self.pending = None
            self.checkpoint()
        return f"{self.origin}/kia-recovery#{self.ticket}"

    def validate(self, ticket):
        if (isinstance(ticket, str) and len(ticket) == 43 and ticket.isascii()
                and time() < self.expires_at and compare_digest(self.ticket, ticket)):
            return
        raise RecoveryError("Run Tell Sirius again for a fresh sign-in link.", 403)

    def start(self, ticket, make_manager, resend=False):
        if not self.ticket:
            self.restore(make_manager)
        self.validate(ticket)
        now = time()
        if self.pending and not resend:
            return None
        if now < self.next_send:
            raise RecoveryError("Wait a minute before requesting another code.", 429)
        self.next_send = now + self.SEND_INTERVAL
        self.checkpoint()
        if self.pending:
            self.pending.manager.send_otp(OTP_NOTIFY_TYPE.SMS)
            return None
        candidate = make_manager()
        result = candidate.login()
        if result is True:
            return self.finish(candidate)
        if not isinstance(result, OTPRequest) or not result.has_sms:
            raise RecoveryError("Kia did not offer SMS for this sign-in.", 409)
        candidate.send_otp(OTP_NOTIFY_TYPE.SMS)
        self.pending = Challenge(candidate)
        self.checkpoint()
        return None

    def verify(self, ticket, code, make_manager=None):
        if not self.ticket:
            self.restore(make_manager)
        self.validate(ticket)
        pending = self.pending
        if not pending:
            raise RecoveryError("This SMS request expired. Run Tell Sirius again.", 409)
        if not isinstance(code, str) or not code.isascii() or not code.isdigit() or not 4 <= len(code) <= 12:
            raise RecoveryError("Enter the digits from the Kia text message.")
        if not pending.verified:
            if pending.attempts >= self.ATTEMPTS:
                raise RecoveryError("Request a fresh sign-in link after five minutes.", 429)
            pending.attempts += 1
            self.checkpoint()
            try:
                pending.manager.verify_otp_and_complete_login(code)
            except AuthenticationError:
                if pending.attempts >= self.ATTEMPTS:
                    self.clear()
                    self.next_send = time() + self.SEND_INTERVAL
                    self.checkpoint()
                    raise RecoveryError("Too many attempts. Wait a minute and run Tell Sirius again.", 429) from None
                raise RecoveryError("Kia rejected that code. Check the text and try again.") from None
            pending.verified = True
        return self.finish(pending.manager)

    def clear(self):
        self.pending = None
        self.ticket = ""
        self.expires_at = 0

    def finish(self, candidate):
        self.store.save(save_remembered_session(candidate.token))
        self.clear()
        return candidate
