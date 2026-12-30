"""Static regression tests for credential-bearing broker log statements."""

import ast
import json
import re
from pathlib import Path

from utils.logging import redact_text

PROJECT_ROOT = Path(__file__).resolve().parents[1]

FORBIDDEN_LOG_PATTERNS = {
    "broker/tradejini/api/order_api.py": (
        'f"cancel_order - Received auth: {auth}"',
        'f"modify_order - Received auth: {auth}"',
    ),
    "broker/fivepaisa/api/auth_api.py": (
        'f"The Request Token response is :{totp_data}"',
        'f"The Access Token response is :{token_data}"',
    ),
    "broker/mstock/api/auth_api.py": (
        'f"Using clientcode: {clientcode}"',
        'f"Available fields in data: {data}"',
        'f"Available fields in data: {final_data}"',
        "refresh_token[:30]",
        "dict(token_response.headers)",
        "token_response.text",
        'f"HTTP Error: {e.response.status_code}, Details: {error_detail}"',
        'f"HTTP Error: {e.response.status_code}, Raw: {e.response.text}"',
    ),
    "broker/mstock/api/funds.py": (
        'f"Full margin data response: {margin_data}"',
        'f"Response body: {e.response.text}"',
        'f"Error details: {error_detail}"',
    ),
    "broker/groww/api/funds.py": (
        'f"Getting margin data with token: {auth_token}..."',
        'f"Funds Details: {response_data}"',
    ),
    "broker/flattrade/api/auth_api.py": (
        'f"Request Data: {data}"',
        'f"Response Content: {response.text}"',
        'f"Exception: {e}"',
    ),
    "broker/dhan/api/auth_api.py": (
        'f"Generating consent for Dhan Client ID: {dhan_client_id}"',
        "BROKER_API_SECRET[:8]",
        'f"Consent generated successfully: {consent_app_id}"',
        'f"Additional Data: {additional_data}"',
        'f"Exception in generate_consent: {str(e)}"',
        'f"Exception in consume_consent: {str(e)}"',
        'f"Dhan authentication successful, client_id: {dhan_client_id}"',
        'f"Exception in authenticate_broker: {str(e)}"',
    ),
    "broker/paytm/api/auth_api.py": (
        'f"Token: {response_data}"',
        'f"Full response: {response_data}"',
    ),
    "broker/kotak/database/master_contract_db.py": (
        "access_token[:10]",
        'f"HTTP {response.status_code} from {base_url_attempt}: {response.text}"',
        'f"Response data: {data_dict}"',
        'f"Unexpected response structure from {base_url_attempt}: {data_dict}"',
        'f"Raw response: {response.text}"',
        'f"HTTP error with {base_url_attempt}: {e}"',
        'f"Error with {base_url_attempt}: {e}"',
    ),
}


def test_listed_broker_logs_do_not_include_credentials():
    """The issue's listed files must not reintroduce known secret dumps."""
    for relative_path, forbidden_patterns in FORBIDDEN_LOG_PATTERNS.items():
        source = (PROJECT_ROOT / relative_path).read_text(encoding="utf-8")
        for pattern in forbidden_patterns:
            assert pattern not in source, f"{relative_path} contains {pattern!r}"


#: Header names whose computed value is not a credential. A new broker header lands either
#: here or in a redaction rule.
NOT_SECRET_HEADERS = frozenset(
    {
        "ClientLocalIp", "ClientPublicIp", "MacAddress", "Source", "User-Agent", "vendorinfo",
        # an HMAC of one request, not replayable for another
        "X-AUTH-SIGNATURE",
        "X-Subscription-Id", "x-request-id", "x-device-id",
        # account and application ids: useless without the matching secret or session
        "appID", "app_id", "client-id", "clientid", "dhanClientId", "partner_id", "x-client-code",
    }
)


def _computed_header_names():
    """Every header a broker adapter sends with a value that is not a literal."""
    names = {}
    for path in sorted((PROJECT_ROOT / "broker").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
            pairs = []
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and "header" in target.id.lower():
                        if isinstance(node.value, ast.Dict):
                            pairs += zip(node.value.keys, node.value.values)
                    elif isinstance(target, ast.Subscript):
                        if "header" in ast.unparse(target.value).lower():
                            pairs.append((target.slice, node.value))
            elif isinstance(node, ast.keyword) and node.arg in ("header", "headers"):
                if isinstance(node.value, ast.Dict):
                    pairs += zip(node.value.keys, node.value.values)
            for key, value in pairs:
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    if not isinstance(value, ast.Constant):
                        names.setdefault(key.value, path.relative_to(PROJECT_ROOT).as_posix())
    return names


def test_every_broker_credential_header_is_masked_when_logged():
    """Adapters log header dicts at DEBUG and vendors echo them, so the redactor must know each name."""
    fake = "FakeVal0123456789abcdefXY"
    names = _computed_header_names()
    assert "Authorization" in names  # the walk still finds headers
    leaked = {
        name: where
        for name, where in names.items()
        if name not in NOT_SECRET_HEADERS
        and any(
            fake in redact_text(line)
            for line in (f"Headers: {{'{name}': '{fake}'}}", json.dumps({name: fake}, indent=2))
        )
    }
    assert not leaked, f"credential headers printed in full: {leaked}"


_SECRET_EXPR = re.compile(
    r"access_?token|auth_?token|refresh_?token|feed_?token|session_?token|request_?token|susertoken|jkey"
    r"|api_?secret|api_?key|session_id|totp|mpin|password|login_packet|client_?id|client_?code|\bucc\b|_ucc"
    r"|\buid\b|_uid\b|\bact_?id|userid|user_id|account_?id|account_number|mobile|phone|pan_number|email|vendor_?code|login_id",
    re.IGNORECASE,
)
#: Expressions that name a secret without printing it: a length or presence check, a choice between two
#: literals, field names, an HTTP status, a vendor's "next step" or "verified" flag.
_PRESENCE_ONLY = re.compile(
    r"^(?:len|bool|type|sorted)\(|present|^'[^']*' if .* else '[^']*'$|\.status_code$|\.get\('next'\)$|Verified'\)$"
)
_LOG_METHODS = frozenset({"debug", "info", "warning", "error", "exception", "critical"})
#: ``user_id`` after these words is OpenAlgo's own login name, which stays readable.
_OPENALGO_USER = re.compile(r"(?:\b[Uu]ser |\(|\bfor |\buser: |OpenAlgo user ID '|Using user_id ')$")


def _flatten(node):
    """A log argument as literal strings and the expressions formatted into it."""
    if isinstance(node, ast.Constant):
        return [str(node.value)]
    if isinstance(node, ast.JoinedStr):
        return [p.value if isinstance(p, ast.Constant) else p.value for p in node.values]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _flatten(node.left) + _flatten(node.right)
    return [node]


def _log_parts(call):
    """The line a log or print call writes: ``%s`` arguments go back into their format."""
    args = call.args
    first = args[0] if args else None
    if len(args) > 1 and isinstance(first, ast.Constant) and "%" in str(first.value):
        pieces = re.split(r"%[-#0-9.]*[sdrif]", str(first.value))
        parts = [pieces[0]]
        for arg, piece in zip(args[1:], pieces[1:], strict=False):
            parts += [*_flatten(arg), piece]
        return parts
    parts = []
    for arg in args:
        parts += [" ", *_flatten(arg)] if parts else _flatten(arg)
    return parts


def test_no_adapter_prints_a_token_or_account_id():
    """Each log line or print naming a secret variable, rendered with a fake value, comes out masked."""
    fake = "918273645564738291"
    leaked, walked = [], set()
    for path in sorted((PROJECT_ROOT / "broker").rglob("*.py")):
        walked.add(path.relative_to(PROJECT_ROOT / "broker").parts[0])
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            is_log = (
                isinstance(func, ast.Attribute)
                and func.attr in _LOG_METHODS
                and "log" in ast.unparse(func.value).lower()
            )
            if not is_log and not (isinstance(func, ast.Name) and func.id == "print"):
                continue
            line, secret = "", False
            for part in _log_parts(node):
                if isinstance(part, str):
                    line += part
                    continue
                # In `error or "no userID"` only the first operand can carry a value.
                expr = ast.unparse(part.values[0] if isinstance(part, ast.BoolOp) else part)
                hit = (
                    _SECRET_EXPR.search(expr)
                    and not _PRESENCE_ONLY.search(expr)
                    and not expr.isupper()
                    and not (expr in ("user_id", "self.user_id", "self._user_id") and _OPENALGO_USER.search(line))
                )
                secret = secret or bool(hit)
                line += fake if hit else "X"
            if secret and fake[:5] in redact_text(line):
                leaked.append(f"{path.relative_to(PROJECT_ROOT).as_posix()}:{node.lineno}")
    assert {"aliceblue", "wisdom", "zerodha"} <= walked
    assert not leaked, f"log lines that print a secret or account id: {leaked}"


#: Body keys filled from an expression naming a secret whose value is not one.
NOT_SECRET_BODY_KEYS = frozenset(
    {
        # application ids, as for the headers above
        "appID", "app_id",
        # 5Paisa's app key in a funds request body that is never logged; "key" names too much to mask
        "key",
        # Fyers' one-time auth code: too common a key to mask, and that adapter never logs the body
        "code",
        # Pocketful's [client_id, "web"] subscribe list, never logged
        "v",
        # a Samco error code mapped to its message; a sentence; a segment looked up with the token
        "EOAUTH001", "message", "segment",
    }
)


def test_every_credential_key_an_adapter_sends_is_masked_when_logged():
    """Adapters log request and login bodies and vendors echo them, so the redactor must know each key."""
    fake = "FakeVal0123456789abcdefXY"
    names = {}
    for path in sorted((PROJECT_ROOT / "broker").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
            pairs = []
            if isinstance(node, ast.Dict):
                pairs = zip(node.keys, node.values, strict=False)
            elif isinstance(node, ast.Assign):
                pairs = [(t.slice, node.value) for t in node.targets if isinstance(t, ast.Subscript)]
            for key, value in pairs:
                if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
                    continue
                if isinstance(value, (ast.Constant, ast.Dict)):
                    continue  # a nested body's own keys are walked on their own
                expr = ast.unparse(value)
                if not _SECRET_EXPR.search(expr):
                    continue
                if not _PRESENCE_ONLY.search(expr):
                    names.setdefault(key.value, path.relative_to(PROJECT_ROOT).as_posix())
    assert "uid" in names  # the walk still finds login bodies
    leaked = {
        name: where
        for name, where in names.items()
        if name not in NOT_SECRET_BODY_KEYS
        and any(
            fake in redact_text(line)
            for line in (f"Response: {{'{name}': '{fake}'}}", json.dumps({name: fake}))
        )
    }
    assert not leaked, f"credential body keys printed in full: {leaked}"


#: Account identity as these brokers' profile, funds, order and login bodies name it.
ACCOUNT_KEYS = (
    "dhanClientId", "clientId", "client_id", "client-id", "clientcode", "x-client-code",
    "user_id", "userId", "user_name", "user_shortname", "fy_id", "ucc", "actId", "accId", "usrId",
    "account_id", "account_number", "placed_by", "email", "email_id", "mobile", "mobileNumber",
    "mobileno", "phone", "pan", "PAN", "pan_number", "greetingName", "bank_account",
    "bank_account_number", "ifsc", "dp_id", "boid", "uid", "uname", "userID", "clientID", "accountID",
    "actid", "loginId",
    "uccid", "dhanClientName", "dhanClientUcc", "broker_user_id", "marketdata_userid",
    "preferred_username", "vendorCode", "session_id", "sessionID", "wsSess", "jwt", "sig",
)


def test_account_identity_is_masked_in_a_logged_broker_body():
    fake = "FAKEID98765"
    lines = {
        key: (f"Response: {{'{key}': '{fake}'}}", json.dumps({key: fake}), json.dumps(json.dumps({key: fake})))
        for key in ACCOUNT_KEYS
    }
    lines["number"] = ('{"dhanClientId": 9876598765}', "{'mobile': 9876598765}")
    lines["labelled"] = (
        f"Using Dhan credentials - Client ID: {fake}",
        f"TOTP Login Request - Mobile: 98765***, UCC: {fake}",
        f"wss://feed.invalid?version=2&clientId={fake}&authType=2",
        "profile email: nobody@example.invalid",
        f"Sent connect for uid {fake}",
        f"Sending auth message: t=c, uid={fake}, actid={fake}, source=TRTP",
        f"DefinEdge uid: {fake}",
        f"Using Shoonya credentials - User ID: {fake}",
        f"Using Firstock user ID '{fake}' from auth_data",
        f"Login Success! UserID: {fake}",
        f"Using feed token auth user_id: {fake}",
        f"Sent OrderSubscribe for client {fake}",
        f"Subscribe for UCC {fake}",
        f"Extracted UCC from JWT: {fake}",
        f"Extracted client ID from token: {fake}",
        f"Using client_code from BROKER_API_KEY: {fake}",
        f"Got new user_id from feed token: {fake}",
        f"Session token generated for account {fake}",
        f"Final values: client_id={fake}",
        f"OTP login initiated for phone: {fake[-5:]}***",
    )
    leaked = [
        key
        for key, variants in lines.items()
        if any(value in redact_text(line) for line in variants for value in (fake, "98765", "nobody@"))
    ]
    assert not leaked, f"account identity printed in full: {leaked}"


def test_account_masking_leaves_ordinary_messages_readable():
    for line in (
        "Failed to send email: Connection refused",
        "Client ID loaded: configured=True length=10",
        "Revoked client_id=Xq3vT9bLm2Zk8aWc5Rd1Yp7Hn4Js6Fg0 reason=logout",
        "Subscribed for client 2 of 10",
        "client_id_present=True",
        "Retrieved token for user_id: admin",
        "{'email': None, 'user_id': None}",
        "Revoked client_id=mcp-public-client reason=logout",
        "Request mobile: not set",
    ):
        assert redact_text(line) == line


def test_no_adapter_log_line_passes_a_value_its_format_cannot_take():
    """``logger.debug("Token : ", token)`` raises inside logging and writes a traceback instead."""
    broken = []
    for path in sorted((PROJECT_ROOT / "broker").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            func = node.func
            if func.attr not in _LOG_METHODS or "log" not in ast.unparse(func.value).lower():
                continue
            if len(node.args) < 2:
                continue
            first = node.args[0]
            is_text = isinstance(first, ast.JoinedStr) or (
                isinstance(first, ast.Constant) and isinstance(first.value, str)
            )
            if is_text and "%" not in ast.unparse(first):
                broken.append(f"{path.relative_to(PROJECT_ROOT).as_posix()}:{node.lineno}")
    assert not broken, f"log calls whose values have no %s to go in: {broken}"
