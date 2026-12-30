"""Static regression tests for credential-bearing broker log statements."""

import ast
import json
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
