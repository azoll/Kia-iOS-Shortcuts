"""SMS recovery for the bridge's configured Kia account."""

from base64 import b64decode, b64encode
from dataclasses import dataclass
from hmac import compare_digest
import json
from secrets import token_urlsafe
from time import monotonic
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

    def load(self):
        try:
            result = self._request("/versions/latest:access")
        except HTTPError as error:
            if error.code == 404:
                return None
            raise
        return b64decode(result["payload"]["data"], validate=True).decode()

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

    def link(self):
        now = monotonic()
        if now >= self.expires_at:
            self.ticket = token_urlsafe(32)
            self.expires_at = now + self.TTL
            self.pending = None
        return f"{self.origin}/kia-recovery#{self.ticket}"

    def validate(self, ticket):
        if (isinstance(ticket, str) and len(ticket) == 43 and ticket.isascii()
                and monotonic() < self.expires_at and compare_digest(self.ticket, ticket)):
            return
        raise RecoveryError("Run Tell Sirius again for a fresh sign-in link.", 403)

    def start(self, ticket, make_manager):
        self.validate(ticket)
        now = monotonic()
        if self.pending:
            return None
        if now < self.next_send:
            raise RecoveryError("Wait a minute before requesting another code.", 429)
        self.next_send = now + self.SEND_INTERVAL
        candidate = make_manager()
        result = candidate.login()
        if result is True:
            return self.finish(candidate)
        if not isinstance(result, OTPRequest) or not result.has_sms:
            raise RecoveryError("Kia did not offer SMS for this sign-in.", 409)
        candidate.send_otp(OTP_NOTIFY_TYPE.SMS)
        self.pending = Challenge(candidate)
        return None

    def verify(self, ticket, code):
        self.validate(ticket)
        pending = self.pending
        if not pending:
            raise RecoveryError("This SMS request expired. Run Tell Sirius again.", 409)
        if not isinstance(code, str) or not code.isascii() or not code.isdigit() or not 4 <= len(code) <= 12:
            raise RecoveryError("Enter the digits from the Kia text message.")
        if not pending.verified:
            pending.attempts += 1
            try:
                pending.manager.verify_otp_and_complete_login(code)
            except AuthenticationError:
                if pending.attempts >= self.ATTEMPTS:
                    self.clear()
                    self.next_send = monotonic() + self.SEND_INTERVAL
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
