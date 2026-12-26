import hashlib
import hmac
import json
import math
import os
import re
import shlex
import uuid
import base64
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from http.client import HTTPException
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, quote_plus, unquote_plus, urlencode, urlparse
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, urlopen


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def load_snapshot(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_snapshot(path, snapshot):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".tmp")
    temporary.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, target)


def load_results(path):
    value = load_snapshot(path)
    return value if isinstance(value, dict) else {}


def save_results(path, results):
    save_snapshot(path, results)


VOLC_OPENAPI_HOST = "open.volcengineapi.com"
VOLC_REGION = "cn-beijing"
VOLC_SERVICE = "ark"
VOLC_ACTIONS = {"volcAgent": "GetAgentPlanAFPUsage", "volcCoding": "GetCodingPlanUsage"}


def _volc_norm_query(params):
    query = ""
    for key in sorted(params.keys()):
        value = params[key]
        if isinstance(value, list):
            for item in value:
                query += quote(key, safe="-_.~") + "=" + quote(str(item), safe="-_.~") + "&"
        else:
            query += quote(key, safe="-_.~") + "=" + quote(str(value), safe="-_.~") + "&"
    return query[:-1].replace("+", "%20")


def _volc_hmac(key, content):
    if isinstance(key, str):
        key = key.encode("utf-8")
    return hmac.new(key, content.encode("utf-8"), hashlib.sha256).digest()


def volcengine_sign(ak, sk, method, path, query, body, region=VOLC_REGION, service=VOLC_SERVICE, content_type="application/json"):
    now = datetime.now(timezone.utc)
    x_date = now.strftime("%Y%m%dT%H%M%SZ")
    x_date_short = x_date[:8]
    if isinstance(body, str):
        body = body.encode("utf-8")
    body_hash = hashlib.sha256(body or b"").hexdigest()
    headers = {"Host": VOLC_OPENAPI_HOST, "X-Date": x_date, "X-Content-Sha256": body_hash, "Content-Type": content_type}
    signed_headers = {}
    for key, value in headers.items():
        if key in ("Content-Type", "Content-Md5", "Host") or key.startswith("X-"):
            signed_headers[key.lower()] = value
    signed_str = "".join(f"{key}:{signed_headers[key]}\n" for key in sorted(signed_headers.keys()))
    sh = ";".join(sorted(signed_headers.keys()))
    canonical_request = "\n".join([method, quote(path, safe="/-_.~").replace("%2F", "/").replace("+", "%20"), _volc_norm_query(query), signed_str, sh, body_hash])
    credential_scope = f"{x_date_short}/{region}/{service}/request"
    hashed_canonical = hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()
    string_to_sign = "\n".join(["HMAC-SHA256", x_date, credential_scope, hashed_canonical])
    k_date = _volc_hmac(sk, x_date_short)
    k_region = _volc_hmac(k_date, region)
    k_service = _volc_hmac(k_region, service)
    k_signing = _volc_hmac(k_service, "request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    headers["Authorization"] = f"HMAC-SHA256 Credential={ak}/{credential_scope}, SignedHeaders={sh}, Signature={signature}"
    return headers


def execute_volcengine_openapi(credentials, action):
    ak = credentials.get("accessKeyId", "")
    sk = credentials.get("secretAccessKey", "")
    if not ak or not sk:
        raise ValueError("missing volcengine credentials")
    query = {"Action": action, "Version": "2024-01-01"}
    body = b"{}"
    headers = volcengine_sign(ak, sk, "POST", "/", query, body)
    url = f"https://{VOLC_OPENAPI_HOST}/?{_volc_norm_query(query)}"
    request = Request(url, data=body, headers=headers, method="POST")
    try:
        with urlopen(request, timeout=35) as response:
            return response.status, response.read().decode("utf-8", errors="replace"), ""
    except HTTPError as error:
        return error.code, error.read().decode("utf-8", errors="replace"), f"HTTP {error.code}"
    except URLError as error:
        return 1, "", str(error.reason)


GOOGLE_OAUTH_URL = "https://oauth2.googleapis.com/token"
# Google gates the current model catalog and quota buckets on the CLI build.
DEFAULT_GOOGLE_UA = (
    "antigravity-cli/1.4.6 (aidev_client; os_type=linux; arch=amd64; "
    "cl=1000353293; auth_method=consumer)"
)
GOOGLE_UA = os.environ.get("GOOGLE_AI_USER_AGENT", DEFAULT_GOOGLE_UA).strip() or DEFAULT_GOOGLE_UA
# Daily first: agy CLI consumes and reports quota on daily-cloudcode-pa;
# fall back to production/sandbox if daily omits the Gemini quota group.
GOOGLE_BASES = [
    "https://daily-cloudcode-pa.googleapis.com",
    "https://cloudcode-pa.googleapis.com",
    "https://daily-cloudcode-pa.sandbox.googleapis.com",
]
GOOGLE_QUOTA_ENDPOINTS = [
    "fetchAvailableModels",
    "retrieveUserQuotaSummary",
    "retrieveUserQuota",
    "loadCodeAssist",
]
def _load_google_clients():
    """Resolve Google AI OAuth client pairs.

    Reads the ``GOOGLE_AI_CLIENTS`` environment variable as a JSON array of
    ``[client_id, client_secret]`` pairs. When unset, falls back to three
    REDACTED placeholders so the module imports cleanly; the refresh call
    will then fail with an explicit error until the operator provides real
    values, keeping credentials out of source code.
    """
    raw = os.environ.get("GOOGLE_AI_CLIENTS", "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(
                "GOOGLE_AI_CLIENTS must be a JSON array of [client_id, client_secret] pairs: "
                f"{exc}"
            ) from exc
        pairs = []
        for item in parsed:
            if (
                isinstance(item, (list, tuple))
                and len(item) == 2
                and isinstance(item[0], str)
                and isinstance(item[1], str)
            ):
                pairs.append((item[0], item[1]))
        if not pairs:
            raise ValueError("GOOGLE_AI_CLIENTS did not contain any valid pairs")
        return pairs
    return [
        ("REDACTED_GOOGLE_CLIENT_ID_1", "REDACTED_GOOGLE_CLIENT_SECRET_1"),
        ("REDACTED_GOOGLE_CLIENT_ID_2", "REDACTED_GOOGLE_CLIENT_SECRET_2"),
        ("REDACTED_GOOGLE_CLIENT_ID_3", "REDACTED_GOOGLE_CLIENT_SECRET_3"),
    ]


GOOGLE_CLIENTS = _load_google_clients()
CREDENTIAL_SOURCES = set(VOLC_ACTIONS) | {"googleAi", "claude"}

CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CLAUDE_WINDOWS = ("five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet", "seven_day_oauth_apps", "seven_day_cowork")


class _NoManagementRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def cliproxy_configured():
    return bool(os.environ.get("CLIPROXYAPI_BASE_URL", "").strip()
                and os.environ.get("CLIPROXYAPI_MANAGEMENT_KEY", "").strip())


def _cliproxy_management(path, payload=None):
    """Use only the operator-configured management server; never expose its response on failure."""
    if not cliproxy_configured():
        raise ValueError("Claude requires CLIPROXYAPI_BASE_URL and CLIPROXYAPI_MANAGEMENT_KEY on the server")
    base = os.environ["CLIPROXYAPI_BASE_URL"].strip().rstrip("/")
    parsed = urlparse(base)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path):
        raise ValueError("CLIPROXYAPI_BASE_URL must be an HTTP(S) origin without credentials or a path")
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = Request(base + "/v0/management/" + path, data=data,
                      headers={"Authorization": "Bearer " + os.environ["CLIPROXYAPI_MANAGEMENT_KEY"].strip(),
                               "Content-Type": "application/json"},
                      method="GET" if payload is None else "POST")
    opener = build_opener(ProxyHandler({}), _NoManagementRedirect())
    try:
        with opener.open(request, timeout=35) as response:
            if response.status != 200:
                raise ValueError("CLIProxyAPI management returned an unsuccessful HTTP status")
            raw = response.read(2097153)
        if len(raw) > 2097152:
            raise ValueError("CLIProxyAPI management response is too large")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("CLIProxyAPI management returned an invalid response")
        return value
    except HTTPError as error:
        raise ValueError(f"CLIProxyAPI management request failed (HTTP {error.code})") from None
    except (URLError, OSError, TimeoutError):
        raise ValueError("CLIProxyAPI management server is unreachable or timed out") from None
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ValueError("CLIProxyAPI management returned invalid JSON") from None


def list_claude_oauth_accounts():
    files = _cliproxy_management("auth-files").get("files")
    if not isinstance(files, list):
        raise ValueError("CLIProxyAPI did not return an OAuth account list")
    accounts = {}
    for item in files:
        if not isinstance(item, dict) or item.get("provider", item.get("type")) != "claude":
            continue
        if item.get("account_type") != "oauth":
            continue
        identity = item.get("id") or item.get("name")
        if not isinstance(identity, str) or not identity or not item.get("auth_index"):
            continue
        # Resolve the current auth_index on every refresh; it can change after reauthentication.
        reference = hashlib.sha256(("claude\0" + identity).encode("utf-8")).hexdigest()
        accounts[reference] = {"authIndex": str(item["auth_index"]),
                               "label": str(item.get("label") or item.get("email") or "Claude OAuth"),
                               "disabled": bool(item.get("disabled"))}
    return accounts


def _claude_usage_valid(payload):
    if not isinstance(payload, dict) or payload.get("error") or payload.get("type") == "error":
        return False
    for name in CLAUDE_WINDOWS:
        window = payload.get(name)
        value = window.get("utilization") if isinstance(window, dict) else None
        if isinstance(value, bool) or value is None or (isinstance(value, str) and not value.strip()):
            continue
        try:
            if math.isfinite(float(value)) and float(value) >= 0:
                return True
        except (ValueError, TypeError):
            continue
    return False


def execute_claude_usage(definition, accounts=None):
    """Query through CLIProxyAPI's token substitution; OAuth secrets never enter dashboard state."""
    try:
        accounts = list_claude_oauth_accounts() if accounts is None else accounts
        account = accounts.get(definition.get("claudeAccountId", ""))
        if not account:
            return 404, "", "Claude OAuth account is missing; reauthenticate in CLIProxyAPI and sync accounts"
        if account["disabled"]:
            return 403, "", "Claude OAuth account is disabled in CLIProxyAPI"
        response = _cliproxy_management("api-call", {
            "authIndex": account["authIndex"], "method": "GET", "url": CLAUDE_USAGE_URL,
            "header": {"Authorization": "Bearer $TOKEN$", "anthropic-beta": "oauth-2025-04-20",
                       "User-Agent": "claude-code/2.1.0"},
        })
        status = response.get("status_code")
        if type(status) is not int or not 100 <= status <= 599:
            return 502, "", "CLIProxyAPI returned an invalid upstream status"
        if status != 200:
            message = ("Claude OAuth authentication failed; reauthenticate in CLIProxyAPI" if status in {401, 403}
                       else "Claude usage query failed")
            return status, "", message
        try:
            body = response.get("body")
            payload = json.loads(body) if isinstance(body, str) else body
        except (ValueError, TypeError):
            payload = None
        if not _claude_usage_valid(payload):
            return 502, "", "Claude returned no valid quota windows"
        # Do not cache response headers, account metadata, spend details or unrelated fields.
        filtered = {name: {key: payload[name][key] for key in ("utilization", "resets_at") if key in payload[name]}
                    for name in CLAUDE_WINDOWS if isinstance(payload.get(name), dict)}
        return 200, json.dumps(filtered, ensure_ascii=False), ""
    except ValueError as error:
        return 502, "", str(error)


def _google_opener(proxy):
    if proxy:
        return build_opener(ProxyHandler({"http": proxy, "https": proxy}))
    return None


class _GoogleDeadlineExceeded(TimeoutError):
    pass


class _GoogleTransportError(Exception):
    pass


def execute_google_ai(credentials, timeout=12, deadline=None, attempts=3):
    refresh_token = credentials.get("refreshToken", "")
    proxy = credentials.get("proxy") or os.environ.get("GOOGLE_AI_PROXY", "")
    if not refresh_token:
        raise ValueError("missing google ai refresh token")
    access_token = None
    last_error = None
    max_attempts = max(1, int(attempts))

    def request_timeout():
        if deadline is None:
            return timeout
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _GoogleDeadlineExceeded("Google AI quota query timed out")
        return min(timeout, remaining)

    def open_with_retry(make_request, tries=max_attempts):
        transport_error = None
        for _ in range(max(1, tries)):
            # Build a fresh Request each attempt: urllib's ProxyHandler mutates Request.type in place.
            request = make_request()
            opener = _google_opener(proxy)
            wait = request_timeout()
            try:
                context = opener.open(request, timeout=wait) if opener else urlopen(request, timeout=wait)
                with context as response:
                    return response.status, response.read().decode("utf-8", errors="replace")
            except _GoogleDeadlineExceeded:
                raise
            except HTTPError as error:
                if error.code in {502, 503, 504}:
                    transport_error = f"HTTP {error.code} {error.reason}"
                    error.close()
                    continue
                raise
            except URLError as error:
                transport_error = str(error.reason)
            except (TimeoutError, ConnectionError, HTTPException) as error:
                # A proxy or Google host stalling or dropping the connection should be retried.
                transport_error = str(error) or type(error).__name__
        raise _GoogleTransportError(transport_error or "request failed")

    for client_id, client_secret in GOOGLE_CLIENTS:
        data = urlencode({
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }).encode("utf-8")
        try:
            _, response_body = open_with_retry(lambda data=data: Request(GOOGLE_OAUTH_URL, data=data, method="POST"))
            access_token = json.loads(response_body).get("access_token")
            if access_token:
                break
        except _GoogleDeadlineExceeded:
            raise
        except HTTPError as error:
            last_error = f"HTTP {error.code}: {error.read().decode('utf-8', errors='replace')[:120]}"
        except _GoogleTransportError as error:
            last_error = str(error)
    if not access_token:
        return 1, "", f"oauth refresh failed: {last_error}"
    body = b"{}"
    project_resolved = False
    last_error = None
    fallback = None
    catalog = None
    summary_fallback = None
    agron_summary = None
    quota_groups = []

    def resolve_project(base, headers):
        nonlocal body, project_resolved
        project_resolved = True
        lca_url = f"{base}/v1internal:loadCodeAssist"
        lca_body = json.dumps({"metadata": {"ideType": "ANTIGRAVITY"}}).encode("utf-8")
        try:
            lca_status, lca_text = open_with_retry(
                lambda: Request(lca_url, data=lca_body, method="POST", headers=dict(headers)),
                tries=1,
            )
            if lca_status != 200:
                return False
            lca_payload = json.loads(lca_text)
        except HTTPError as lca_error:
            lca_error.close()
            return False
        except (_GoogleTransportError, ValueError):
            return False
        project = lca_payload.get("cloudaicompanionProject") if isinstance(lca_payload, dict) else None
        if not isinstance(project, str) or not project.strip():
            return False
        body = json.dumps({"project": project.strip()}).encode("utf-8")
        return True

    for endpoint in GOOGLE_QUOTA_ENDPOINTS:
        for base in GOOGLE_BASES:
            url = f"{base}/v1internal:{endpoint}"
            headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json", "User-Agent": GOOGLE_UA}
            tries = 1 if (endpoint == "fetchAvailableModels" and catalog is not None) else max_attempts
            try:
                try:
                    status, response_body = open_with_retry(
                        lambda url=url, headers=headers, body=body: Request(url, data=body, method="POST", headers=dict(headers)),
                        tries=tries,
                    )
                except HTTPError as error:
                    if (error.code in {400, 403}
                            and endpoint in {"retrieveUserQuotaSummary", "retrieveUserQuota"}
                            and not project_resolved):
                        error.close()
                        if resolve_project(base, headers):
                            status, response_body = open_with_retry(
                                lambda url=url, headers=headers, body=body: Request(url, data=body, method="POST", headers=dict(headers)),
                                tries=tries,
                            )
                        else:
                            raise
                    else:
                        raise
                try:
                    payload = json.loads(response_body)
                except ValueError:
                    payload = None
                value = _google_quota_value(payload)
                if endpoint == "fetchAvailableModels":
                    if isinstance(value.get("models"), dict):
                        candidate = google_ai_model_quota(value)
                        has_agron = bool(_google_agron_models(value))
                        if (catalog is None or has_agron or (candidate and (
                                fallback is None or _google_model_priority(candidate["modelId"], candidate.get("planLabel") == "Agron") < fallback[0]))):
                            catalog = value
                            if has_agron:
                                fallback = None
                combined = dict(value)
                if catalog is not None:
                    combined["models"] = catalog["models"]
                quota_groups = _google_merge_quota_groups(quota_groups, value.get("groups"))
                if quota_groups:
                    combined["groups"] = quota_groups
                packed = (status, json.dumps(combined), "")
                supports_agron = bool(_google_agron_models(combined))
                gemini_periods = _google_group_periods(combined)
                complete_gemini = {"5h", "weekly"}.issubset(gemini_periods)
                if supports_agron:
                    periods = _google_group_periods(combined, agron=True)
                    if "weekly" in periods and complete_gemini:
                        return packed
                    if periods:
                        agron_summary = packed
                elif gemini_periods:
                    summary_fallback = packed
                    if endpoint != "fetchAvailableModels" and "weekly" in gemini_periods:
                        return packed
                model = google_ai_model_quota(combined)
                if model:
                    priority = _google_model_priority(model["modelId"], model.get("planLabel") == "Agron")
                    if fallback is None or priority <= fallback[0]:
                        fallback = (priority, packed)
                    if endpoint not in {"fetchAvailableModels", "retrieveUserQuotaSummary"} and fallback[0][0] <= 1:
                        return fallback[1]
                if endpoint == "fetchAvailableModels" and supports_agron:
                    break
                last_error = f"HTTP {status} no preferred Google AI quota @ {base}/{endpoint}"
            except HTTPError as error:
                last_error = f"HTTP {error.code} {error.reason} @ {base}/{endpoint}"
                error.close()
            except _GoogleTransportError as error:
                last_error = f"{error} @ {base}/{endpoint}"
            except _GoogleDeadlineExceeded:
                if agron_summary:
                    return agron_summary
                if summary_fallback and not _google_agron_models(catalog):
                    return summary_fallback
                if fallback:
                    return fallback[1]
                raise
        if endpoint == "retrieveUserQuotaSummary":
            if agron_summary:
                return agron_summary
            if not _google_agron_models(catalog) and summary_fallback:
                return summary_fallback
            if fallback and fallback[0][0] <= 1:
                return fallback[1]
    if fallback:
        return fallback[1]
    return 1, "", f"quota endpoints failed: {last_error}"


def _google_quota_value(payload):
    if not isinstance(payload, dict) or payload.get("error") or payload.get("success") is False:
        return {}
    value = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    return {} if value.get("error") or value.get("success") is False else value


def _google_merge_quota_groups(current, incoming):
    """Keep real windows returned by different hosts, without inflating quota."""
    groups = {}
    for group in current + (incoming if isinstance(incoming, list) else []):
        if not isinstance(group, dict) or not isinstance(group.get("displayName"), str):
            continue
        key = re.sub(r"[^a-z0-9]", "", group["displayName"].lower())
        previous = groups.get(key, {})
        buckets = {}
        for bucket in previous.get("buckets", []) + (group.get("buckets") if isinstance(group.get("buckets"), list) else []):
            if not isinstance(bucket, dict):
                continue
            bucket_key = str(bucket.get("bucketId") or bucket.get("window", "")).lower()
            old_fraction = _google_quota_fraction(buckets.get(bucket_key, {}))
            fraction = _google_quota_fraction(bucket)
            if bucket_key not in buckets or (fraction is not None and (old_fraction is None or fraction <= old_fraction)):
                buckets[bucket_key] = bucket
        groups[key] = {**previous, **group, "buckets": list(buckets.values())}
    return list(groups.values())


def _google_quota_fraction(bucket):
    fraction = bucket.get("remainingFraction")
    if fraction is None:
        fraction = bucket.get("remaining_fraction")
    if isinstance(fraction, bool) or fraction is None or not isinstance(fraction, (int, float, str)):
        return None
    try:
        fraction = float(fraction)
    except (TypeError, ValueError, OverflowError):
        return None
    return fraction if math.isfinite(fraction) and 0 <= fraction <= 1 else None


def _google_agron_models(payload):
    models = _google_quota_value(payload).get("models")
    if not isinstance(models, dict):
        return {}
    return {model_id: model for model_id, model in models.items()
            if isinstance(model_id, str) and re.fullmatch(r"[A-Za-z0-9._-]+", model_id)
            and isinstance(model, dict) and model.get("disabled") is not True
            and model.get("available") is not False and model.get("isInternal") is not True
            and any(marker in " ".join(str(v) for v in (model_id, model.get("displayName", ""), model.get("model", ""))).lower()
                    for marker in ("argon", "agron"))}


def _google_group_buckets(payload, agron=False):
    value = _google_quota_value(payload)
    groups = value.get("groups")
    if not isinstance(groups, list):
        return []
    groups = [group for group in groups if isinstance(group, dict)]
    if agron:
        groups = [g for g in groups if any(m in str(g.get("displayName", "")).lower() for m in ("argon", "agron"))]
    else:
        groups = [g for g in groups if not any(m in str(g.get("displayName", "")).lower() for m in ("argon", "agron"))]
    preferred = ("gemini4argon", "gemini4agron") if agron else ("geminimodels",)
    group = next((g for name in preferred for g in groups
                  if re.sub(r"[^a-z0-9]", "", str(g.get("displayName", "")).lower()) == name), None)
    if group is None:
        group = next((g for g in groups if agron or "gemini" in str(g.get("displayName", "")).lower()), {})
    buckets = group.get("buckets")
    return buckets if isinstance(buckets, list) else []


def _google_group_periods(payload, agron=False):
    buckets = _google_group_buckets(payload, agron=agron)
    periods = {}
    for bucket in buckets:
        if not isinstance(bucket, dict):
            continue
        name = str(bucket.get("window", "")).lower()
        if name not in {"5h", "weekly"}:
            continue
        fraction = _google_quota_fraction(bucket)
        if fraction is None:
            continue
        # A duplicate bucket must not inflate the account's usable quota.
        if name not in periods or fraction * 100 < periods[name]["remainingPercent"]:
            reset_at = bucket.get("resetTime") or bucket.get("reset_at")
            periods[name] = {"remainingPercent": fraction * 100,
                             "resetAt": reset_at if isinstance(reset_at, str) else None}
    return periods


def _google_model_priority(model_id, agron=False):
    if agron:
        if model_id.lower() == "gemini-4-argon":
            return (-4, model_id)
        if model_id.lower().startswith("gemini-4-argon-"):
            return (-3, model_id)
        return (-2 if model_id.lower() == "gemini-4-agron" else -1, model_id)
    version = re.match(r"^gemini-(\d+)(?:\.(\d+))?(?:\.(\d+))?", model_id)
    numbers = tuple(-int(part or 0) for part in version.groups()) if version else (0, 0, 0)
    variant = 1 if model_id.endswith("-tiered") else 2 if re.search(r"-(high|medium|low)$", model_id) else 0
    return (0 if version else 1, *numbers, variant, model_id)


def google_ai_model_quota(payload):
    """Choose a real Gemini model quota without assigning an unknown period."""
    value = _google_quota_value(payload)
    agron_models = _google_agron_models(payload)
    buckets = value.get("buckets")
    candidates = [(b.get("modelId") if b.get("modelId") is not None else b.get("model_id"), b)
                  for b in buckets if isinstance(b, dict)] if isinstance(buckets, list) else []
    models = value.get("models")
    if isinstance(models, dict):
        candidates.extend((model_id, model.get("quotaInfo") if model.get("quotaInfo") is not None else model.get("quota_info"))
                          for model_id, model in models.items() if isinstance(model, dict))
    quotas = []
    for model_id, bucket in candidates:
        if not isinstance(model_id, str) or not isinstance(bucket, dict):
            continue
        metadata = models.get(model_id) if isinstance(models, dict) else None
        if isinstance(metadata, dict) and (metadata.get("disabled") is True
                or metadata.get("available") is False or metadata.get("isInternal") is True):
            continue
        if agron_models:
            if model_id not in agron_models:
                continue
        elif not re.fullmatch(r"gemini-[a-z0-9._-]+", model_id) or any(m in model_id for m in ("argon", "agron")):
            continue
        fraction = _google_quota_fraction(bucket)
        if fraction is None:
            continue
        reset_at = bucket.get("resetTime") or bucket.get("reset_at")
        quotas.append({"modelId": model_id, "remainingPercent": fraction * 100,
                       "resetAt": reset_at if isinstance(reset_at, str) else None})
        if agron_models:
            metadata = agron_models[model_id]
            name = " ".join(str(v) for v in (model_id, metadata.get("displayName", ""), metadata.get("model", ""))).lower()
            quotas[-1].update(planLabel="Agron", modelName="GEMINI 4 ARGON" if "argon" in name else "GEMINI 4 AGRON")
    return min(quotas, key=lambda q: (_google_model_priority(q["modelId"], bool(agron_models)), q["remainingPercent"])) if quotas else None


def google_ai_quota_periods(payload):
    """Extract explicit Gemini windows for rotation; model quotas have no period."""
    buckets = _google_group_buckets(payload)
    declared = {str(bucket.get("window", "")).lower() for bucket in buckets if isinstance(bucket, dict)}
    periods = _google_group_periods(payload)
    if "5h" in periods:
        return {"fiveHour": periods["5h"], "weekly": periods.get("weekly")}
    if "5h" not in declared and "weekly" in periods:
        return {"fiveHour": None, "weekly": periods["weekly"], "weeklyOnly": True}
    raise ValueError("Google AI did not return a valid Gemini 5-hour quota")


def query_agy_quotas(accounts, credentials, account_ids):
    """Query only the requested Google accounts; never change persisted state."""
    def query(account_id):
        definition = accounts.get(account_id, {})
        result = {"ok": False, "status": None, "updatedAt": None,
                  "fiveHour": None, "weekly": None, "fallback": None}
        if not isinstance(definition, dict) or definition.get("source") != "googleAi":
            result["error"] = "account is not a configured Google AI account"
            return result
        refresh_token = definition.get("refreshToken") or credentials.get("googleAi", {}).get("refreshToken", "")
        if not refresh_token:
            result["error"] = "Google AI refresh token is not configured"
            return result
        try:
            code, body, _ = execute_google_ai(
                {"refreshToken": refresh_token,
                 "proxy": definition.get("proxy") or os.environ.get("GOOGLE_AI_PROXY", "")},
                timeout=10, deadline=time.monotonic() + 45,
            )
            result["status"] = code
            if not is_success_status(code):
                result["error"] = "Google AI quota query failed"
                return result
            payload = json.loads(body)
            try:
                result.update(google_ai_quota_periods(payload))
            except ValueError:
                # Accounts without the Gemini Models group only expose a per-model
                # quota. That has no explicit 5-hour/weekly window, so it stays a
                # non-successful query for this API, but the value is reported for
                # callers that can use a model-level fallback.
                model = google_ai_model_quota(payload)
                if model is None:
                    raise
                result["fallback"] = {
                    "modelId": model["modelId"],
                    "remainingPercent": model["remainingPercent"],
                    "resetAt": model.get("resetAt"),
                }
                result["error"] = "Google AI returned no explicit 5-hour window; only a per-model quota is available"
            else:
                result.update(ok=True, updatedAt=now_iso())
        except (ValueError, OSError, TimeoutError, TypeError):
            # Provider responses and exception text may contain credentials.
            result["error"] = "Google AI quota query failed or returned invalid 5-hour data"
        return result

    with ThreadPoolExecutor(max_workers=min(5, len(account_ids))) as pool:
        results = dict(zip(account_ids, pool.map(query, account_ids)))
    return {"ok": any(result["ok"] for result in results.values()), "accounts": results}


def mask_secret(secret):
    if not secret:
        return ""
    if len(secret) <= 8:
        return "****"
    return secret[:4] + "****" + secret[-4:]


def load_credentials(path):
    value = load_snapshot(path)
    return value if isinstance(value, dict) else {}


def save_credentials(path, credentials):
    save_snapshot(path, credentials)


def load_order(path):
    value = load_snapshot(path)
    if not isinstance(value, dict):
        return []
    order = value.get("order")
    return [str(item) for item in order if isinstance(item, (str, int))] if isinstance(order, list) else []


def save_order(path, order):
    save_snapshot(path, {"order": list(order)})


def load_hidden(path):
    value = load_snapshot(path)
    if not isinstance(value, dict):
        return []
    hidden = value.get("hidden")
    return [str(item) for item in hidden if isinstance(item, (str, int))] if isinstance(hidden, list) else []


def save_hidden(path, hidden):
    save_snapshot(path, {"hidden": list(hidden)})


# Read-only quota summary for home dashboards (e.g. Home Assistant). It mirrors the
# card headline logic in index.html (pct, quotaCandidates, longestPeriodInfo, status)
# and never includes curl text, tokens or raw provider responses.
SOURCE_NAMES = {
    "codexUsage": "Codex", "codexCredits": "Codex", "codexNewApi": "Codex", "codexNewApiCredits": "Codex",
    "minimax": "MiniMax", "volcCoding": "火山方舟", "volcAgent": "火山方舟", "kimi": "Kimi", "claude": "Claude",
    "longcat": "LongCat", "qianwen": "千问AI", "zhipuCoding": "智谱AI", "googleAi": "Google AI",
}
PERIOD_LABELS = {
    "5h": "5小时额度", "session": "当前窗口额度", "当前窗口": "当前窗口额度", "今日用量": "今日额度", "weekly": "周额度",
    "7d": "7天额度", "1w": "周额度", "周额度": "周额度", "本周用量": "本周额度", "monthly": "月额度", "月额度": "月额度",
    "本月用量": "本月额度", "time": "MCP月额度", "订阅": "订阅额度", "订阅额度": "订阅额度", "免费额度": "免费额度",
    "付费额度": "付费额度", "当前额度": "当前额度", "其他额度": "其他额度",
}


def _finite(value):
    if isinstance(value, bool) or value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _clamp_percent(value):
    return max(0.0, min(100.0, value))


def period_rank(name):
    key = str(name or "").lower()
    if key in ("5h", "session", "当前窗口", "今日用量"):
        return 1
    if key in ("weekly", "7d", "1w", "周额度", "本周用量") or key.endswith("周额度"):
        return 2
    if key in ("monthly", "月额度", "本月用量"):
        return 3
    if key in ("订阅", "订阅额度", "免费额度", "付费额度", "当前额度", "其他额度"):
        return 4
    return 0


def period_display_name(name):
    key = str(name if name is not None else "").strip()
    return PERIOD_LABELS.get(key) or PERIOD_LABELS.get(key.lower()) or key


def quota_candidates(item):
    candidates = []
    for period in item.get("periods") or []:
        used = _finite(period.get("usedPercent"))
        if used is not None and period.get("available") is not False:
            candidates.append({"rank": period_rank(period.get("name")), "name": period.get("name"), "used": _clamp_percent(used),
                               "resetAt": period.get("resetAt") or period.get("expireTime") or None})
    for window in item.get("windows") or []:
        if window.get("available") is False:
            continue
        interval = window.get("interval")
        if isinstance(interval, dict) and _finite(interval.get("usedPercent")) is not None:
            candidates.append({"rank": 1, "name": window.get("name") or "5h", "used": _clamp_percent(_finite(interval["usedPercent"])),
                               "resetAt": interval.get("resetAt") or None})
        weekly = window.get("weekly")
        if isinstance(weekly, dict) and weekly.get("available") is not False and _finite(weekly.get("usedPercent")) is not None:
            candidates.append({"rank": 2, "name": "weekly", "used": _clamp_percent(_finite(weekly["usedPercent"])),
                               "resetAt": weekly.get("resetAt") or None})
        if _finite(window.get("usedPercent")) is not None:
            candidates.append({"rank": period_rank(window.get("name")), "name": window.get("name"),
                               "used": _clamp_percent(_finite(window["usedPercent"])), "resetAt": window.get("resetAt") or None})
    return candidates


def longest_period_info(item):
    candidates = quota_candidates(item)
    if not candidates:
        return None
    if item.get("planLabel") == "Agron":
        primary = next((c for c in candidates if c["name"] == item.get("primaryPeriodName")), None)
        if primary:
            return {"used": primary["used"], "label": period_display_name(primary["name"]), "resetAt": primary["resetAt"]}
    rank = max(c["rank"] for c in candidates)
    selected = [c for c in candidates if c["rank"] == rank]
    used = max(c["used"] for c in selected)
    source = next((c for c in selected if c["used"] == used), selected[0])
    return {"used": used, "label": period_display_name(source["name"]), "resetAt": source["resetAt"]}


def quota_pct(item):
    if item.get("planLabel") == "Agron" and _finite(item.get("used")) is not None:
        return _finite(item["used"])
    values = [v for v in (_finite(p.get("usedPercent")) for p in (item.get("periods") or [])) if v is not None]
    values += [v for v in (_finite(w.get("usedPercent")) for w in (item.get("windows") or [])) if v is not None]
    if _finite(item.get("usedPercent")) is not None:
        values.append(_finite(item["usedPercent"]))
    if values:
        return max(values)
    used, limit = _finite(item.get("used")), _finite(item.get("limit"))
    if used is not None and limit is not None and limit > 0:
        return used / limit * 100
    return 0.0


def quota_status(item):
    if not item:
        return "未加载", "warn"
    if item.get("limit") == 0:
        return "已过期", "bad"
    display = round(quota_pct(item) * 10) / 10
    if display >= 100:
        return "无法使用", "bad"
    if display >= 90:
        return "接近上限", "warn"
    return "已同步", "ok"


def _iso_time(value):
    number = _finite(value)
    if number is not None:
        return datetime.fromtimestamp(number / 1000, timezone.utc).isoformat()
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).isoformat()
        except ValueError:
            return None
    return None


def build_summary(accounts, snapshot, results, order, hidden):
    state = {key: value for key, value in snapshot.items() if isinstance(value, dict)} if isinstance(snapshot, dict) else {}
    credits_id = next((aid for aid, acc in accounts.items() if acc.get("source") == "codexNewApiCredits"), None)
    new_api_id = next((aid for aid, acc in accounts.items() if acc.get("source") == "codexNewApi"), None)
    if credits_id and new_api_id and credits_id in state:
        credits, target = state[credits_id], state.get(new_api_id) or {"windows": []}
        state[new_api_id] = {**target, "resetCards": credits.get("resetCards", target.get("resetCards")),
                             "updatedAt": target.get("updatedAt") or credits.get("updatedAt")}
    ordered = [aid for aid in order if aid in accounts] + [aid for aid in accounts if aid not in order]
    hidden_ids = set(hidden)
    items = []
    for aid in dict.fromkeys(ordered):
        acc = accounts[aid]
        source = acc.get("source", "")
        if source == "codexNewApiCredits" or aid in hidden_ids:
            continue
        label = str(acc.get("label") or "")
        if source == "claude":
            label = label[:5]
        provider = SOURCE_NAMES.get(source, source)
        data = state.get(aid)
        info = longest_period_info(data) if data else None
        text, level = quota_status(data)
        result = results.get(aid) if isinstance(results.get(aid), dict) else {}
        items.append({
            "id": aid,
            "name": f"{provider} · {label}" if label else provider,
            "provider": provider,
            "source": source,
            "usedPercent": round(info["used"], 2) if info else None,
            "remainingPercent": round(100 - info["used"], 2) if info else None,
            "period": info["label"] if info else None,
            "resetAt": _iso_time(info["resetAt"]) if info else None,
            "resetCards": data.get("resetCards") if data else None,
            "status": text,
            "level": level,
            "refreshOk": result.get("ok") if "ok" in result else None,
            "updatedAt": _iso_time((data or {}).get("updatedAt")),
        })
    levels = [item["level"] for item in items]
    times = [item["updatedAt"] for item in items if item["updatedAt"]]
    return {
        "total": len(items),
        "ok": levels.count("ok"),
        "warn": levels.count("warn"),
        "bad": levels.count("bad"),
        "updatedAt": max(times) if times else None,
        "accounts": items,
    }


def is_success_status(status):
    return status == 200


def should_skip_source(source, accounts):
    sources = {acc.get("source", "") for acc in accounts.values() if isinstance(acc, dict)}
    skip_usage = "codexNewApi" in sources and source == "codexUsage"
    skip_credits = "codexNewApiCredits" in sources and source == "codexCredits"
    return skip_usage or skip_credits


def find_matching_newapi_account(curl, requests):
    """Find an existing NewAPI account for the same Codex endpoint."""
    url, _ = parse_curl(curl)
    parsed = urlparse(url)
    source = infer_source(curl)
    for account_id, definition in requests.items():
        if definition.get("source") != source:
            continue
        try:
            existing_url, _ = parse_curl(definition.get("curl", ""))
        except ValueError:
            continue
        existing = urlparse(existing_url)
        if existing.hostname == parsed.hostname and existing.port == parsed.port and existing.path == parsed.path:
            return account_id
    return None


def provider_response_ok(source, code, body):
    """Treat HTTP 200 business-error responses as failed provider calls."""
    if not is_success_status(code):
        return False
    if source == "claude":
        try:
            return _claude_usage_valid(json.loads(body))
        except (TypeError, ValueError):
            return False
    if source == "googleAi":
        try:
            payload = json.loads(body)
            if _google_agron_models(payload):
                return bool(_google_group_periods(payload, agron=True) or google_ai_model_quota(payload))
            return bool(_google_group_periods(payload) or google_ai_model_quota(payload))
        except (TypeError, ValueError):
            return False
    if source not in {NEWAPI_CODEX_USAGE_PATH, NEWAPI_CODEX_CREDITS_PATH, "qianwen", "zhipuCoding", "minimax"}:
        return True
    try:
        payload = json.loads(body)
    except (TypeError, ValueError):
        return False
    if source == "qianwen":
        data = payload.get("data")
        return isinstance(data, dict) and data.get("success") is not False and not data.get("errorCode") and not data.get("errorMsg")
    if source == "zhipuCoding":
        data = payload.get("data")
        return isinstance(data, dict) and isinstance(data.get("limits"), list)
    if source == "minimax":
        base_resp = payload.get("base_resp")
        if isinstance(base_resp, dict):
            return base_resp.get("status_code") == 0
        return True
    return payload.get("success") is not False and "Unauthorized" not in str(payload.get("message", ""))


def provider_response_error(source, body):
    if source == "googleAi":
        return "Google AI did not return usable Gemini quota data"
    if source not in {NEWAPI_CODEX_USAGE_PATH, NEWAPI_CODEX_CREDITS_PATH, "qianwen", "zhipuCoding", "minimax"}:
        return ""
    try:
        payload = json.loads(body)
    except (TypeError, ValueError):
        return ""
    if not isinstance(payload, dict):
        return ""
    if source in {NEWAPI_CODEX_USAGE_PATH, NEWAPI_CODEX_CREDITS_PATH}:
        return str(payload.get("message") or "").strip()[:200]
    if source == "zhipuCoding":
        return str(payload.get("message") or payload.get("msg") or payload.get("error") or "").strip()
    if source == "minimax":
        base_resp = payload.get("base_resp")
        if isinstance(base_resp, dict):
            return str(base_resp.get("status_msg") or "").strip()
        return ""
    data = payload.get("data")
    if not isinstance(data, dict):
        return ""
    return str(data.get("errorMsg") or data.get("errorCode") or "").strip()


MINIMAX_HOSTS = {"www.minimaxi.com", "www.minimax.cn"}

ALLOWED_HOSTS = {
    "chatgpt.com",
    *MINIMAX_HOSTS,
    "console.volcengine.com",
    "www.kimi.com",
    "auth.kimi.com",
    "longcat.chat",
    "cs-data.qianwenai.com",
    "www.bigmodel.cn",
}
# NewAPI gateway hosts allowed to serve /api/channel/{id}/codex/{usage,usage/reset-credits}.
# Configurable via NEWAPI_HOSTS env var (comma-separated hostnames). Defaults to the
# empty set; deployments that import NewAPI Codex curls must set this to the host
# portion of the gateway URL (e.g. NEWAPI_HOSTS=newapi.example.lan,newapi.other).
NEWAPI_HOSTS = {item.strip() for item in os.environ.get("NEWAPI_HOSTS", "").split(",") if item.strip()}
# Pattern matching any NewAPI Codex channel URL path: /api/channel/{digits}/codex/usage
# or /api/channel/{digits}/codex/usage/reset-credits. channelId is intentionally
# not pinned so any NewAPI channel with Codex usage is recognized.
NEWAPI_CODEX_USAGE_PATTERN = re.compile(r"^/api/channel/\d+/codex/usage(?:/reset-credits)?/?$")
NEWAPI_CODEX_USAGE_PATH = "codexNewApi"
NEWAPI_CODEX_CREDITS_PATH = "codexNewApiCredits"


def _newapi_request_allowed(parsed):
    """Return True if the URL targets a whitelisted NewAPI host with a known Codex path."""
    if parsed.hostname not in NEWAPI_HOSTS:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    return bool(NEWAPI_CODEX_USAGE_PATTERN.match(parsed.path))
ALLOWED_OPTIONS_WITH_VALUE = {
    "-H", "--header", "-b", "--cookie", "-d", "--data", "--data-raw", "--data-binary",
    "-X", "--request", "-A", "--user-agent", "--connect-timeout", "--max-time", "--url", "-x", "--proxy",
}
ALLOWED_OPTIONS = {"--compressed", "-s", "--silent", "-S", "--show-error", "-f", "--fail", "--fail-with-body", "-G", "--get", "-k", "--insecure"}
COMBINED_FLAGS = {"-sS", "-Ss", "-fsS", "-sSf"}


def parse_curl(command):
    normalized = command.replace("\\\n", " ").strip()
    if not normalized or "\n" in normalized or "\r" in normalized:
        raise ValueError("curl command contains unsupported shell syntax")
    tokens = shlex.split(normalized)
    if not tokens or Path(tokens[0]).name != "curl":
        raise ValueError("command must start with curl")
    args = ["curl"]
    urls = []
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token in COMBINED_FLAGS:
            args.extend(["-s", "-S"])
            index += 1
            continue
        if token in ALLOWED_OPTIONS:
            args.append(token)
            index += 1
            continue
        if token == "--url":
            if index + 1 >= len(tokens):
                raise ValueError("missing value for --url")
            urls.append(tokens[index + 1])
            index += 2
            continue
        if token.startswith("--url="):
            urls.append(token[6:])
            index += 1
            continue
        if token in ALLOWED_OPTIONS_WITH_VALUE:
            if index + 1 >= len(tokens):
                raise ValueError(f"missing value for {token}")
            args.extend([token, tokens[index + 1]])
            index += 2
            continue
        if token.startswith("-"):
            raise ValueError(f"unsupported curl option: {token}")
        urls.append(token)
        index += 1
    if len(urls) != 1:
        raise ValueError("curl command must contain exactly one URL")
    parsed = urlparse(urls[0])
    if parsed.hostname in ALLOWED_HOSTS and parsed.scheme == "https":
        pass
    elif _newapi_request_allowed(parsed):
        pass
    else:
        raise ValueError("URL host is not allowed")
    args.append(urls[0])
    return urls[0], args


def infer_source(command):
    url, _ = parse_curl(command)
    parsed = urlparse(url)
    path = parsed.path
    if parsed.hostname == "chatgpt.com":
        if path.endswith("/rate-limit-reset-credits"):
            return "codexCredits"
        if path.endswith("/usage"):
            return "codexUsage"
        return "codex"
    if parsed.hostname in NEWAPI_HOSTS and NEWAPI_CODEX_USAGE_PATTERN.match(path):
        if path.endswith("/reset-credits"):
            return NEWAPI_CODEX_CREDITS_PATH
        return NEWAPI_CODEX_USAGE_PATH
    if parsed.hostname == "www.kimi.com" and path.endswith("GetSubscriptionStats"):
        return "kimi"
    if parsed.hostname == "longcat.chat" and path.endswith("token-packs/summary"):
        return "longcat"
    if parsed.hostname == "cs-data.qianwenai.com" and path.endswith("/data/api.json") and "tokenplan" in parsed.query:
        return "qianwen"
    if parsed.hostname == "www.bigmodel.cn" and path.rstrip("/") == "/api/monitor/usage/quota/limit":
        return "zhipuCoding"
    if parsed.hostname in MINIMAX_HOSTS:
        return "minimax"
    if parsed.hostname == "console.volcengine.com" and path.endswith("GetCodingPlanUsage"):
        return "volcCoding"
    if parsed.hostname == "console.volcengine.com" and path.endswith(("GetAgentPlanUsageDetails", "GetAgentPlanAFPUsage")):
        return "volcAgent"
    raise ValueError("unable to infer source from URL")


KIMI_VERIFICATION_HEADERS = {"authorization", "cookie", "x-traffic-id"}
KIMI_IGNORED_HEADERS = {"connection", "content-length", "host"}
KIMI_REFRESH_URL = "https://auth.kimi.com/api/account.gateway.v1.AuthService/RefreshToken"
KIMI_REFRESH_IGNORED_HEADERS = KIMI_IGNORED_HEADERS | {"content-type"}
KIMI_DYNAMIC_HEADERS = {
    "origin",
    "referer",
    "r-timezone",
    "user-agent",
    "x-language",
    "x-msh-device-id",
    "x-msh-platform",
    "x-msh-session-id",
    "x-msh-version",
    "x-traffic-id",
}
KIMI_DEFAULT_REFRESH_HEADERS = {
    "accept": "*/*",
    "accept-language": "zh-CN,zh;q=0.9",
    "connect-protocol-version": "1",
    "origin": "https://www.kimi.com",
    "r-timezone": "Asia/Hong_Kong",
    "referer": "https://www.kimi.com/",
    "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36",
    "x-msh-platform": "web",
    "x-msh-version": "2.0.0",
}


def _normalize_curl_header_name(raw):
    return raw.split(":", 1)[0].strip().rstrip(";").strip().lower()


def _curl_header_entries(args):
    entries = []
    index = 1
    while index < len(args) - 1:
        token = args[index]
        if token in {"-H", "--header"}:
            raw = args[index + 1]
            name = _normalize_curl_header_name(raw)
            if name:
                entries.append((name, raw))
            index += 2
            continue
        if token in {"-b", "--cookie"}:
            entries.append(("cookie", f"Cookie: {args[index + 1]}"))
            index += 2
            continue
        if token in {"-A", "--user-agent"}:
            entries.append(("user-agent", f"User-Agent: {args[index + 1]}"))
            index += 2
            continue
        if token in ALLOWED_OPTIONS_WITH_VALUE:
            index += 2
            continue
        index += 1
    return entries


def _curl_header_value(raw):
    _, separator, value = raw.partition(":")
    return value.lstrip() if separator else ""


def _decode_jwt_payload(token):
    parts = str(token).split(".")
    if len(parts) != 3:
        return {}
    try:
        encoded = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
        payload = json.loads(base64.urlsafe_b64decode(encoded).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def kimi_refresh_headers_for_token(token, existing_headers=None):
    """Complete direct-token configuration without requiring a copied cURL."""
    headers = dict(KIMI_DEFAULT_REFRESH_HEADERS)
    if isinstance(existing_headers, dict):
        headers.update({str(name).lower(): str(value) for name, value in existing_headers.items()})
    payload = _decode_jwt_payload(token)
    claims = {
        "x-msh-device-id": payload.get("device_id"),
        "x-msh-session-id": payload.get("ssid"),
        "x-traffic-id": payload.get("sub"),
    }
    headers.update({name: str(value) for name, value in claims.items() if value not in (None, "")})
    return headers


def parse_kimi_refresh_curl(refresh_curl):
    """Extract the Kimi refresh token and safe request headers from a cURL."""
    refresh_url, refresh_args = parse_curl(refresh_curl)
    endpoint = urlparse(refresh_url)
    expected = urlparse(KIMI_REFRESH_URL)
    if (endpoint.scheme, endpoint.hostname, endpoint.port, endpoint.path) != (
        expected.scheme,
        expected.hostname,
        expected.port,
        expected.path,
    ):
        raise ValueError("Kimi RefreshToken cURL must target the RefreshToken endpoint")

    request, proxy = build_http_request(refresh_args)
    if proxy:
        raise ValueError("Kimi RefreshToken cURL must not contain a proxy")
    if request.method != "POST" or request.data is None:
        raise ValueError("Kimi RefreshToken cURL must contain a POST JSON body")
    try:
        payload = json.loads(request.data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("Kimi RefreshToken body must be valid JSON") from error
    if not isinstance(payload, dict) or not str(payload.get("refresh_token", "")).strip():
        raise ValueError("Kimi RefreshToken body must contain refresh_token")

    headers = {}
    for name, raw in _curl_header_entries(refresh_args):
        if name not in KIMI_REFRESH_IGNORED_HEADERS:
            headers[name] = _curl_header_value(raw)
    return str(payload["refresh_token"]).strip(), headers


def _replace_curl_headers(existing_curl, updates):
    """Replace selected headers in an existing parsed cURL without changing its body."""
    existing_url, existing_args = parse_curl(existing_curl)
    merged = [existing_args[0]]
    replaced = set()
    index = 1
    while index < len(existing_args) - 1:
        token = existing_args[index]
        if token in {"-H", "--header"}:
            raw = existing_args[index + 1]
            name = _normalize_curl_header_name(raw)
            if name in updates:
                if name not in replaced:
                    merged.extend(["-H", f"{name}: {updates[name]}"])
                    replaced.add(name)
            else:
                merged.extend([token, raw])
            index += 2
            continue
        if token in {"-b", "--cookie"}:
            if "cookie" in updates:
                if "cookie" not in replaced:
                    merged.extend(["-H", f"Cookie: {updates['cookie']}"])
                    replaced.add("cookie")
            else:
                merged.extend([token, existing_args[index + 1]])
            index += 2
            continue
        if token in {"-A", "--user-agent"}:
            if "user-agent" in updates:
                if "user-agent" not in replaced:
                    merged.extend(["-H", f"User-Agent: {updates['user-agent']}"])
                    replaced.add("user-agent")
            else:
                merged.extend([token, existing_args[index + 1]])
            index += 2
            continue
        if token in ALLOWED_OPTIONS_WITH_VALUE:
            merged.extend([token, existing_args[index + 1]])
            index += 2
            continue
        merged.append(token)
        index += 1
    for name, value in updates.items():
        if name not in replaced:
            merged.extend(["-H", f"{name}: {value}"])
    merged.append(existing_url)
    return " ".join(shlex.quote(arg) for arg in merged)


def _extract_json_value(payload, keys):
    if isinstance(payload, dict):
        for key, value in payload.items():
            if str(key).lower() in keys and isinstance(value, str) and value.strip():
                return value.strip()
        for value in payload.values():
            found = _extract_json_value(value, keys)
            if found:
                return found
    elif isinstance(payload, list):
        for value in payload:
            found = _extract_json_value(value, keys)
            if found:
                return found
    return ""


def _response_error_message(body):
    try:
        payload = json.loads(body)
    except (TypeError, ValueError):
        return ""
    if not isinstance(payload, dict):
        return ""
    details = payload.get("details")
    if isinstance(details, list):
        for detail in details:
            if not isinstance(detail, dict):
                continue
            debug = detail.get("debug")
            if isinstance(debug, dict):
                reason = debug.get("reason")
                if isinstance(reason, str) and reason.strip():
                    return reason.strip()[:160]
            value = detail.get("value")
            if isinstance(value, str) and value.strip():
                return value.strip()[:160]
    for key in ("message", "error_description", "error", "msg", "code"):
        value = payload.get(key)
        if isinstance(value, (str, int, float)) and str(value).strip():
            return str(value).strip()[:160]
    return ""


def _set_cookie_pairs(headers):
    pairs = {}
    for value in headers or []:
        pair = str(value).split(";", 1)[0].strip()
        name, separator, cookie_value = pair.partition("=")
        if separator and name.strip():
            pairs[name.strip()] = cookie_value.strip()
    return pairs


def _merge_cookie_header(existing_cookie, set_cookie_headers):
    cookies = {}
    for part in str(existing_cookie or "").split(";"):
        name, separator, value = part.strip().partition("=")
        if separator and name:
            cookies[name] = value
    for name, value in _set_cookie_pairs(set_cookie_headers).items():
        if value:
            cookies[name] = value
        else:
            cookies.pop(name, None)
    return "; ".join(f"{name}={value}" for name, value in cookies.items())


def _kimi_subscription_headers(curl):
    _, args = parse_curl(curl)
    return {name: _curl_header_value(raw) for name, raw in _curl_header_entries(args)}


def refresh_kimi_access_token(definition):
    """Refresh Kimi credentials and return an updated subscription cURL definition."""
    refresh_token = str(definition.get("kimiRefreshToken", "")).strip()
    if not refresh_token:
        return 0, {}, "missing Kimi RefreshToken configuration"
    configured_headers = definition.get("kimiRefreshHeaders", {})
    headers = {
        str(name).lower(): str(value)
        for name, value in configured_headers.items()
        if isinstance(name, str) and name.lower() not in KIMI_REFRESH_IGNORED_HEADERS
    } if isinstance(configured_headers, dict) else {}
    headers["content-type"] = "application/json"
    body = json.dumps({"refresh_token": refresh_token}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    request = Request(KIMI_REFRESH_URL, data=body, headers=headers, method="POST")
    try:
        with urlopen(request, timeout=35) as response:
            response_body = response.read().decode("utf-8", errors="replace")
            response_headers = response.headers.get_all("Set-Cookie", [])
            status = response.status
    except HTTPError as error:
        response_body = error.read().decode("utf-8", errors="replace")
        response_headers = error.headers.get_all("Set-Cookie", []) if error.headers else []
        return error.code, {}, f"Kimi RefreshToken HTTP {error.code}: {_response_error_message(response_body) or error.reason}"
    except URLError as error:
        return 1, {}, f"Kimi RefreshToken request failed: {error.reason}"

    if status != 200:
        return status, {}, f"Kimi RefreshToken HTTP {status}: {_response_error_message(response_body) or 'request failed'}"
    try:
        payload = json.loads(response_body)
    except json.JSONDecodeError:
        return status, {}, "Kimi RefreshToken returned invalid JSON"
    access_token = _extract_json_value(payload, {"access_token", "accesstoken", "token"})
    if not access_token:
        return status, {}, "Kimi RefreshToken response did not contain an access token"
    new_refresh_token = _extract_json_value(payload, {"refresh_token", "refreshtoken"})
    updated = dict(definition)
    updated["kimiRefreshToken"] = new_refresh_token or refresh_token
    subscription_headers = _kimi_subscription_headers(definition.get("curl", ""))
    updates = {"authorization": f"Bearer {access_token}"}
    updates.update({name: value for name, value in headers.items() if name in KIMI_DYNAMIC_HEADERS})
    cookie = _merge_cookie_header(subscription_headers.get("cookie", ""), response_headers)
    if cookie:
        updates["cookie"] = cookie
    updated["curl"] = _replace_curl_headers(definition.get("curl", ""), updates)
    return status, updated, ""


def merge_verification_curl(existing_curl, verification_curl, ignored_headers, required_prefixes, source_name, equivalent_hosts=()):
    """Merge verification headers from a new cURL into an existing one.

    Args:
        existing_curl: The original cURL command to update.
        verification_curl: The new cURL command containing fresh headers.
        ignored_headers: Set of header names to skip (e.g. connection, content-length).
        required_prefixes: Tuple of header name prefixes that must be present (e.g. ("authorization", "cookie", "x-msh-")).
        source_name: Human-readable source name for error messages.
        equivalent_hosts: Provider aliases accepted for the same endpoint; the saved URL stays unchanged.
    """
    existing_url, existing_args = parse_curl(existing_curl)
    verification_url, verification_args = parse_curl(verification_curl)
    if infer_source(existing_curl) != infer_source(verification_curl):
        raise ValueError(f"both requests must target the same {source_name} endpoint")
    existing_endpoint = urlparse(existing_url)
    verification_endpoint = urlparse(verification_url)
    existing_host = existing_endpoint.hostname
    verification_host = verification_endpoint.hostname
    if existing_host in equivalent_hosts and verification_host in equivalent_hosts:
        verification_host = existing_host
    if (existing_endpoint.scheme, existing_host, existing_endpoint.port, existing_endpoint.path) != (
        verification_endpoint.scheme,
        verification_host,
        verification_endpoint.port,
        verification_endpoint.path,
    ):
        raise ValueError(f"new {source_name} request must target the existing endpoint")
    updates = {
        name: raw
        for name, raw in _curl_header_entries(verification_args)
        if name not in ignored_headers
    }
    if not updates or not any(name.startswith(required_prefixes) for name in updates):
        raise ValueError(f"new {source_name} request is missing verification headers")
    merged = [existing_args[0]]
    replaced = set()
    index = 1
    while index < len(existing_args) - 1:
        token = existing_args[index]
        if token in {"-H", "--header"}:
            raw = existing_args[index + 1]
            name = _normalize_curl_header_name(raw)
            if name in updates:
                if name not in replaced:
                    merged.extend(["-H", updates[name]])
                    replaced.add(name)
            else:
                merged.extend([token, raw])
            index += 2
            continue
        if token in {"-b", "--cookie"}:
            if "cookie" in updates:
                if "cookie" not in replaced:
                    merged.extend(["-H", updates["cookie"]])
                    replaced.add("cookie")
            else:
                merged.extend([token, existing_args[index + 1]])
            index += 2
            continue
        if token in {"-A", "--user-agent"}:
            if "user-agent" in updates:
                if "user-agent" not in replaced:
                    merged.extend(["-H", updates["user-agent"]])
                    replaced.add("user-agent")
            else:
                merged.extend([token, existing_args[index + 1]])
            index += 2
            continue
        if token in ALLOWED_OPTIONS_WITH_VALUE:
            merged.extend([token, existing_args[index + 1]])
            index += 2
            continue
        merged.append(token)
        index += 1
    for name, raw in _curl_header_entries(verification_args):
        if name in updates and name not in replaced:
            merged.extend(["-H", raw])
            replaced.add(name)
    merged.append(existing_args[-1])
    return " ".join(shlex.quote(arg) for arg in merged)


def merge_kimi_verification_curl(existing_curl, verification_curl):
    return merge_verification_curl(
        existing_curl,
        verification_curl,
        KIMI_IGNORED_HEADERS,
        ("authorization", "cookie", "x-msh-"),
        "Kimi",
    )


def merge_minimax_verification_curl(existing_curl, verification_curl):
    return merge_verification_curl(
        existing_curl,
        verification_curl,
        {"connection", "content-length", "host"},
        ("cookie", "authorization", "x-"),
        "MiniMax",
        equivalent_hosts=MINIMAX_HOSTS,
    )


def merge_qianwen_verification_curl(existing_curl, verification_curl):
    """Renew browser session headers and the form's sec_token, keeping query parameters and business data."""
    existing_url, existing_args = parse_curl(existing_curl)
    verification_url, verification_args = parse_curl(verification_curl)
    if any(infer_source(command) != "qianwen" for command in (existing_curl, verification_curl)):
        raise ValueError("both requests must target the Qianwen usage endpoint")
    existing_route = parse_qs(urlparse(existing_url).query, keep_blank_values=True)
    verification_route = parse_qs(urlparse(verification_url).query, keep_blank_values=True)
    for key in ("product", "action", "api"):
        if (len(existing_route.get(key, [])) != 1
                or existing_route[key] != verification_route.get(key)):
            raise ValueError("new Qianwen request must target the existing usage API")
    if not existing_route["api"][0].endswith("/usage"):
        raise ValueError("Qianwen verification updates require a usage API request")
    verification_request, _ = build_http_request(verification_args)
    if not verification_request.get_header("Cookie", "").strip():
        raise ValueError("new Qianwen request must include the complete login Cookie")

    def form_body(args):
        bodies = []
        index = 1
        while index < len(args) - 1:
            option = args[index]
            if option in {"-G", "--get"}:
                raise ValueError("Qianwen verification updates require a form POST request")
            if option in {"-d", "--data", "--data-raw", "--data-binary"}:
                bodies.append(args[index + 1])
            index += 2 if option in ALLOWED_OPTIONS_WITH_VALUE else 1
        if len(bodies) > 1:
            raise ValueError("Qianwen request must contain a single form body")
        return bodies[0] if bodies else ""

    existing_body = form_body(existing_args)
    verification_body = form_body(verification_args)
    existing_form = parse_qs(existing_body, keep_blank_values=True)
    verification_form = parse_qs(verification_body, keep_blank_values=True)
    tokens = verification_form.get("sec_token", [])
    if "sec_token" in existing_form or tokens:
        if len(tokens) != 1 or not tokens[0].strip():
            raise ValueError("new Qianwen request must include a fresh sec_token; copy the complete usage cURL")
        existing_request, _ = build_http_request(existing_args)
        for request in (existing_request, verification_request):
            if (not request.data or request.get_method() != "POST"
                    or request.get_header("Content-type", "").split(";", 1)[0].strip().lower() != "application/x-www-form-urlencoded"):
                raise ValueError("Qianwen sec_token updates require a URL-encoded form body")
        if len(existing_form.get("sec_token", [])) > 1:
            raise ValueError("saved Qianwen request contains duplicate sec_token fields")

    ignored_headers = {"connection", "content-length", "host", "content-type"}
    merged = merge_verification_curl(
        existing_curl, verification_curl, ignored_headers, ("cookie",), "Qianwen",
    )
    _, merged_args = parse_curl(merged)
    updated = [merged_args[0]]
    index = 1
    while index < len(merged_args) - 1:
        option = merged_args[index]
        if option in {"-H", "--header"} and _normalize_curl_header_name(merged_args[index + 1]) in {"connection", "content-length", "host"}:
            index += 2
            continue
        if option in {"-d", "--data", "--data-raw", "--data-binary"} and tokens:
            parts = existing_body.split("&")
            parts = [part.split("=", 1)[0] + "=" + quote_plus(tokens[0])
                     if unquote_plus(part.split("=", 1)[0]) == "sec_token" else part
                     for part in parts]
            if "sec_token" not in existing_form:
                parts.append("sec_token=" + quote_plus(tokens[0]))
            updated.extend([option, "&".join(parts)])
            index += 2
            continue
        if option in ALLOWED_OPTIONS_WITH_VALUE:
            updated.extend([option, merged_args[index + 1]])
            index += 2
            continue
        updated.append(option)
        index += 1
    updated.append(existing_url)
    return " ".join(shlex.quote(arg) for arg in updated)


def load_requests(path):
    value = load_snapshot(path)
    if not isinstance(value, dict):
        return {}
    migrated = {}
    needs_migration = False
    for key, definition in value.items():
        if not isinstance(definition, dict):
            continue
        if "source" not in definition and "curl" in definition:
            needs_migration = True
            account_id = f"acc_{uuid.uuid4().hex[:12]}"
            migrated[account_id] = {"source": key, "label": "", "curl": definition.get("curl", ""), "updatedAt": definition.get("updatedAt")}
        else:
            migrated[key] = definition
    if needs_migration:
        save_requests(path, migrated)
    return migrated


def save_requests(path, requests):
    save_snapshot(path, requests)


def build_http_request(args):
    url = args[-1]
    headers = {}
    body = None
    method = None
    use_get = False
    proxy = None
    index = 1
    while index < len(args) - 1:
        token = args[index]
        if token in {"-H", "--header"}:
            raw = args[index + 1]
            key, separator, value = raw.partition(":")
            if separator:
                headers[key.strip()] = value.strip()
            elif raw.strip().rstrip(";").strip():
                headers[raw.strip().rstrip(";").strip()] = ""
            else:
                raise ValueError("invalid header")
            index += 2
            continue
        if token in {"-b", "--cookie"}:
            headers["Cookie"] = args[index + 1]
            index += 2
            continue
        if token in {"-A", "--user-agent"}:
            headers["User-Agent"] = args[index + 1]
            index += 2
            continue
        if token in {"-x", "--proxy"}:
            proxy = args[index + 1]
            index += 2
            continue
        if token in {"-X", "--request"}:
            method = args[index + 1].upper()
            index += 2
            continue
        if token in {"-d", "--data", "--data-raw", "--data-binary"}:
            body = args[index + 1].encode("utf-8")
            index += 2
            continue
        if token in {"-G", "--get"}:
            use_get = True
        index += 1
    if use_get and body is not None:
        url += ("&" if "?" in url else "?") + body.decode("utf-8")
        body = None
        method = "GET"
    elif body is not None and method is None:
        method = "POST"
    return Request(url, data=body, headers=headers, method=method or "GET"), proxy


def execute_curl(command):
    _, args = parse_curl(command)
    request, proxy = build_http_request(args)
    try:
        opener = build_opener(ProxyHandler({"http": proxy, "https": proxy})) if proxy else None
        response_context = opener.open(request, timeout=35) if opener else urlopen(request, timeout=35)
        with response_context as response:
            body = response.read().decode("utf-8", errors="replace")
            return response.status, body, ""
    except HTTPError as error:
        return error.code, error.read().decode("utf-8", errors="replace"), f"HTTP {error.code}"
    except URLError as error:
        return 1, "", str(error.reason)


REFRESH_WORKERS = 8
REFRESH_STATE_LOCK = threading.Lock()


class ClaudeCatalog:
    """Resolve the CLIProxyAPI Claude catalog at most once per refresh request."""

    def __init__(self):
        self._lock = threading.Lock()
        self._loaded = False
        self._catalog = None
        self._error = ""

    def get(self):
        with self._lock:
            if not self._loaded:
                try:
                    self._catalog = list_claude_oauth_accounts()
                except ValueError as error:
                    self._error = str(error)
                self._loaded = True
            return self._catalog, self._error


def refresh_account(definition, credentials, claude_catalog):
    """Query one saved account; return its result and any rotated definition to persist."""
    source = definition.get("source", "")
    refreshed_definition = None
    try:
        if source in VOLC_ACTIONS:
            ak = definition.get("ak") or credentials.get("volc", {}).get("accessKeyId", "")
            sk = definition.get("sk") or credentials.get("volc", {}).get("secretAccessKey", "")
            if ak and sk:
                code, stdout, stderr = execute_volcengine_openapi({"accessKeyId": ak, "secretAccessKey": sk}, VOLC_ACTIONS[source])
            else:
                code, stdout, stderr = execute_curl(definition.get("curl", ""))
        elif source == "claude":
            catalog, catalog_error = claude_catalog.get()
            if catalog_error:
                code, stdout, stderr = 502, "", catalog_error
            else:
                code, stdout, stderr = execute_claude_usage(definition, catalog)
        elif source == "googleAi":
            refresh_token = definition.get("refreshToken") or credentials.get("googleAi", {}).get("refreshToken", "")
            proxy = definition.get("proxy") or os.environ.get("GOOGLE_AI_PROXY", "")
            if refresh_token:
                code, stdout, stderr = execute_google_ai(
                    {"refreshToken": refresh_token, "proxy": proxy},
                    timeout=6,
                    deadline=time.monotonic() + 60,
                    attempts=6,
                )
            else:
                code, stdout, stderr = execute_curl(definition.get("curl", ""))
        elif source == "kimi" and definition.get("kimiRefreshToken"):
            code, refreshed_definition, stderr = refresh_kimi_access_token(definition)
            if refreshed_definition:
                code, stdout, stderr = execute_curl(refreshed_definition.get("curl", ""))
            else:
                stdout = ""
                if code == 200:
                    code = 502
        else:
            code, stdout, stderr = execute_curl(definition.get("curl", ""))
        provider_ok = provider_response_ok(source, code, stdout)
        if not provider_ok and is_success_status(code):
            stderr = stderr or provider_response_error(source, stdout) or "provider returned an unsuccessful business response"
        updated_at = now_iso() if provider_ok else None
        return {"ok": provider_ok, "status": code, "body": stdout, "error": stderr, "updatedAt": updated_at}, refreshed_definition
    except (ValueError, OSError, TimeoutError) as error:
        return {"ok": False, "status": None, "body": "", "error": str(error)}, refreshed_definition


class DashboardHandler(SimpleHTTPRequestHandler):
    snapshot_path = Path(os.environ.get("SNAPSHOT_PATH", "/data/snapshot.json"))
    requests_path = Path(os.environ.get("REQUESTS_PATH", "/data/requests.json"))
    results_path = Path(os.environ.get("RESULTS_PATH", "/data/results.json"))
    credentials_path = Path(os.environ.get("CREDENTIALS_PATH", "/data/credentials.json"))
    order_path = Path(os.environ.get("ORDER_PATH", "/data/order.json"))
    hidden_path = Path(os.environ.get("HIDDEN_PATH", "/data/hidden.json"))

    def do_GET(self):
        if self.path == "/api/snapshot":
            self.send_json(load_snapshot(self.snapshot_path))
            return
        if self.path == "/api/requests":
            accounts = load_requests(self.requests_path)
            masked = {}
            for aid, acc in accounts.items():
                item = dict(acc)
                item.pop("proxy", None)
                kimi_refresh_configured = bool(item.get("kimiRefreshToken"))
                item.pop("kimiRefreshToken", None)
                item.pop("kimiRefreshHeaders", None)
                if acc.get("source") == "kimi":
                    item["hasKimiRefreshToken"] = kimi_refresh_configured
                if "sk" in item:
                    item["sk"] = mask_secret(item["sk"])
                    item["hasCreds"] = True
                if "refreshToken" in item:
                    item["refreshToken"] = mask_secret(item["refreshToken"])
                    item["hasCreds"] = True
                masked[aid] = item
            self.send_json(masked)
            return
        if self.path == "/api/results":
            self.send_json(load_results(self.results_path))
            return
        if self.path == "/api/summary":
            self.send_json(build_summary(load_requests(self.requests_path), load_snapshot(self.snapshot_path),
                                         load_results(self.results_path), load_order(self.order_path),
                                         load_hidden(self.hidden_path)))
            return
        if self.path == "/api/order":
            self.send_json({"order": load_order(self.order_path)})
            return
        if self.path == "/api/hidden":
            self.send_json({"hidden": load_hidden(self.hidden_path)})
            return
        if self.path == "/api/credentials":
            creds = load_credentials(self.credentials_path)
            masked = {}
            for source, cred in creds.items():
                if isinstance(cred, dict):
                    masked[source] = {"accessKeyId": cred.get("accessKeyId", ""), "secretAccessKey": mask_secret(cred.get("secretAccessKey", "")), "configured": bool(cred.get("accessKeyId") and cred.get("secretAccessKey"))}
            self.send_json(masked)
            return
        if self.path in ("", "/", "/index.html"):
            html_path = Path("/srv/index.html")
            if html_path.exists():
                body = html_path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
        super().do_GET()

    def do_POST(self):
        if self.path not in {"/api/snapshot", "/api/requests", "/api/refresh", "/api/credentials", "/api/order", "/api/hidden", "/api/agy/quotas", "/api/claude/accounts"}:
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 524288:
                raise ValueError("invalid payload size")
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("snapshot must be an object")
            if self.path == "/api/claude/accounts":
                oauth_accounts = list_claude_oauth_accounts()
                requests = load_requests(self.requests_path)
                existing = {item.get("claudeAccountId"): aid for aid, item in requests.items()
                            if item.get("source") == "claude"}
                account_ids = []
                added = 0
                for reference, account in oauth_accounts.items():
                    if account["disabled"]:
                        continue
                    account_id = existing.get(reference)
                    if not account_id:
                        account_id = f"acc_{uuid.uuid4().hex[:12]}"
                        requests[account_id] = {"source": "claude", "label": account["label"], "curl": "",
                                                "claudeAccountId": reference, "updatedAt": now_iso()}
                        added += 1
                    account_ids.append(account_id)
                if added:
                    save_requests(self.requests_path, requests)
                self.send_json({"ok": True, "accountIds": account_ids, "added": added})
                return
            if self.path == "/api/agy/quotas":
                account_ids = payload.get("accountIds")
                if (not isinstance(account_ids, list) or not 1 <= len(account_ids) <= 20
                        or any(not isinstance(aid, str) or not aid.strip() for aid in account_ids)):
                    raise ValueError("accountIds must contain 1 to 20 non-empty account IDs")
                account_ids = list(dict.fromkeys(account_ids))
                # Avoid load_requests' legacy migration: this API is read-only.
                accounts = load_snapshot(self.requests_path)
                if not isinstance(accounts, dict):
                    accounts = {}
                self.send_json(query_agy_quotas(accounts, load_credentials(self.credentials_path), account_ids))
                return
            if self.path == "/api/snapshot":
                save_snapshot(self.snapshot_path, payload)
                self.send_json({"ok": True})
                return
            if self.path == "/api/requests":
                account_id = str(payload.get("id", "")).strip()
                curl = str(payload.get("curl", "")).strip()
                label = str(payload.get("label", "")).strip()
                ak = str(payload.get("ak", "")).strip()
                sk_input = str(payload.get("sk", "")).strip()
                refresh_token = str(payload.get("refreshToken", "")).strip()
                proxy_input = str(payload.get("proxy", "")).strip()
                explicit_source = str(payload.get("source", "")).strip()
                requests = load_requests(self.requests_path)
                existing = requests.get(account_id, {}) if account_id else {}
                if "kimiRefreshToken" in payload:
                    if not account_id:
                        raise ValueError("id is required for Kimi RefreshToken updates")
                    if existing.get("source") != "kimi":
                        raise ValueError("account is not a Kimi account")
                    refresh_token_value = str(payload.get("kimiRefreshToken", "")).strip()
                    if not refresh_token_value:
                        raise ValueError("kimiRefreshToken is required")
                    updated = dict(existing)
                    updated["kimiRefreshToken"] = refresh_token_value
                    updated["kimiRefreshHeaders"] = kimi_refresh_headers_for_token(
                        refresh_token_value,
                        existing.get("kimiRefreshHeaders", {}),
                    )
                    updated["updatedAt"] = now_iso()
                    requests[account_id] = updated
                    save_requests(self.requests_path, requests)
                    self.send_json({"ok": True, "id": account_id, "source": "kimi", "updatedAt": updated["updatedAt"]})
                    return
                if "kimiRefreshCurl" in payload:
                    if not account_id:
                        raise ValueError("id is required for Kimi RefreshToken updates")
                    if existing.get("source") != "kimi":
                        raise ValueError("account is not a Kimi account")
                    refresh_curl = str(payload.get("kimiRefreshCurl", "")).strip()
                    if not refresh_curl:
                        raise ValueError("kimiRefreshCurl is required")
                    refresh_token_value, refresh_headers = parse_kimi_refresh_curl(refresh_curl)
                    updated = dict(existing)
                    updated["kimiRefreshToken"] = refresh_token_value
                    updated["kimiRefreshHeaders"] = refresh_headers
                    updated["updatedAt"] = now_iso()
                    requests[account_id] = updated
                    save_requests(self.requests_path, requests)
                    self.send_json({"ok": True, "id": account_id, "source": "kimi", "updatedAt": updated["updatedAt"]})
                    return
                if "kimiVerificationCurl" in payload:
                    if not account_id:
                        raise ValueError("id is required for Kimi verification updates")
                    if existing.get("source") != "kimi":
                        raise ValueError("account is not a Kimi account")
                    verification_curl = str(payload.get("kimiVerificationCurl", "")).strip()
                    if not verification_curl:
                        raise ValueError("kimiVerificationCurl is required")
                    updated = dict(existing)
                    updated["curl"] = merge_kimi_verification_curl(existing.get("curl", ""), verification_curl)
                    updated["updatedAt"] = now_iso()
                    requests[account_id] = updated
                    save_requests(self.requests_path, requests)
                    self.send_json({"ok": True, "id": account_id, "source": "kimi", "updatedAt": updated["updatedAt"]})
                    return
                if "minimaxVerificationCurl" in payload:
                    if not account_id:
                        raise ValueError("id is required for MiniMax verification updates")
                    if existing.get("source") != "minimax":
                        raise ValueError("account is not a MiniMax account")
                    verification_curl = str(payload.get("minimaxVerificationCurl", "")).strip()
                    if not verification_curl:
                        raise ValueError("minimaxVerificationCurl is required")
                    updated = dict(existing)
                    updated["curl"] = merge_minimax_verification_curl(existing.get("curl", ""), verification_curl)
                    updated["updatedAt"] = now_iso()
                    requests[account_id] = updated
                    save_requests(self.requests_path, requests)
                    self.send_json({"ok": True, "id": account_id, "source": "minimax", "updatedAt": updated["updatedAt"]})
                    return
                if "qianwenVerificationCurl" in payload:
                    if not account_id:
                        raise ValueError("id is required for Qianwen verification updates")
                    if existing.get("source") != "qianwen":
                        raise ValueError("account is not a Qianwen account")
                    verification_curl = str(payload.get("qianwenVerificationCurl", "")).strip()
                    if not verification_curl:
                        raise ValueError("qianwenVerificationCurl is required")
                    updated = dict(existing)
                    updated["curl"] = merge_qianwen_verification_curl(existing.get("curl", ""), verification_curl)
                    updated["updatedAt"] = now_iso()
                    requests[account_id] = updated
                    save_requests(self.requests_path, requests)
                    self.send_json({"ok": True, "id": account_id, "source": "qianwen", "updatedAt": updated["updatedAt"]})
                    return
                if not curl and existing:
                    curl = existing.get("curl", "")
                if curl:
                    source = infer_source(curl)
                    if not account_id and source in {NEWAPI_CODEX_USAGE_PATH, NEWAPI_CODEX_CREDITS_PATH}:
                        account_id = find_matching_newapi_account(curl, requests) or ""
                elif explicit_source in CREDENTIAL_SOURCES and not existing:
                    source = explicit_source
                    if source == "claude":
                        raise ValueError("use /api/claude/accounts to sync Claude OAuth accounts")
                    if source in VOLC_ACTIONS and not (ak and sk_input):
                        raise ValueError("ak and sk are required for volcengine accounts")
                    if source == "googleAi" and not refresh_token:
                        raise ValueError("refreshToken is required for google ai accounts")
                    curl = ""
                elif existing.get("source") in CREDENTIAL_SOURCES:
                    source = existing["source"]
                    curl = ""
                else:
                    raise ValueError("curl is required")
                account_id = account_id or f"acc_{uuid.uuid4().hex[:12]}"
                definition = {"source": source, "label": label, "curl": curl, "updatedAt": payload.get("updatedAt")}
                if source in VOLC_ACTIONS:
                    definition["ak"] = ak or existing.get("ak", "")
                    definition["sk"] = sk_input or existing.get("sk", "")
                if source == "googleAi":
                    definition["refreshToken"] = refresh_token or existing.get("refreshToken", "")
                    definition["proxy"] = proxy_input or existing.get("proxy", "")
                if source == "claude":
                    definition["claudeAccountId"] = existing.get("claudeAccountId", "")
                if source == "kimi" and existing.get("source") == "kimi":
                    definition["kimiRefreshToken"] = existing.get("kimiRefreshToken", "")
                    definition["kimiRefreshHeaders"] = existing.get("kimiRefreshHeaders", {})
                requests[account_id] = definition
                save_requests(self.requests_path, requests)
                self.send_json({"ok": True, "id": account_id, "source": source})
                return
            if self.path == "/api/credentials":
                source = str(payload.get("source", "volc")).strip()
                ak = str(payload.get("accessKeyId", "")).strip()
                sk = str(payload.get("secretAccessKey", "")).strip()
                creds = load_credentials(self.credentials_path)
                if not ak and not sk:
                    creds.pop(source, None)
                else:
                    creds[source] = {"accessKeyId": ak, "secretAccessKey": sk}
                save_credentials(self.credentials_path, creds)
                self.send_json({"ok": True, "source": source})
                return
            if self.path == "/api/order":
                order = payload.get("order")
                if not isinstance(order, list):
                    raise ValueError("order must be an array")
                cleaned = [str(item).strip() for item in order if isinstance(item, (str, int)) and str(item).strip()]
                save_order(self.order_path, cleaned)
                self.send_json({"ok": True, "order": cleaned})
                return
            if self.path == "/api/hidden":
                hidden = payload.get("hidden")
                if not isinstance(hidden, list):
                    raise ValueError("hidden must be an array")
                cleaned = []
                for item in hidden:
                    value = str(item).strip()
                    if isinstance(item, (str, int)) and value and value not in cleaned:
                        cleaned.append(value)
                save_hidden(self.hidden_path, cleaned)
                self.send_json({"ok": True, "hidden": cleaned})
                return
            credentials = load_credentials(self.credentials_path)
            accounts = load_requests(self.requests_path)
            account_ids = payload.get("accountIds")
            if "accountIds" in payload:
                if (not isinstance(account_ids, list) or not 1 <= len(account_ids) <= 20
                        or any(not isinstance(aid, str) or aid not in accounts for aid in account_ids)):
                    raise ValueError("accountIds must contain 1 to 20 saved account IDs")
            targets = [(account_id, definition) for account_id, definition in accounts.items()
                       if (account_ids is None or account_id in account_ids)
                       and not should_skip_source(definition.get("source", ""), accounts)]
            claude_catalog = ClaudeCatalog()

            def run(target):
                account_id, definition = target
                result, refreshed_definition = refresh_account(definition, credentials, claude_catalog)
                self.persist_refresh(account_id, result, refreshed_definition)
                return account_id, result

            if payload.get("stream") is True:
                self.stream_refresh(run, targets)
                return
            with ThreadPoolExecutor(max_workers=max(1, min(REFRESH_WORKERS, len(targets)))) as pool:
                results = dict(pool.map(run, targets))
            self.send_json(results)
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as error:
            self.send_error(400, str(error))

    def do_DELETE(self):
        if self.path != "/api/requests":
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 524288:
                raise ValueError("invalid payload size")
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            account_id = str(payload.get("id", "")).strip()
            if not account_id:
                raise ValueError("id is required")
            requests = load_requests(self.requests_path)
            requests.pop(account_id, None)
            save_requests(self.requests_path, requests)
            results = load_results(self.results_path)
            results.pop(account_id, None)
            save_results(self.results_path, results)
            order = [item for item in load_order(self.order_path) if item != account_id]
            save_order(self.order_path, order)
            hidden = [item for item in load_hidden(self.hidden_path) if item != account_id]
            save_hidden(self.hidden_path, hidden)
            self.send_json({"ok": True, "id": account_id})
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as error:
            self.send_error(400, str(error))

    def persist_refresh(self, account_id, result, refreshed_definition):
        """Persist one finished account; reload under the lock so concurrent refreshes merge."""
        if not refreshed_definition and not result["ok"]:
            return
        with REFRESH_STATE_LOCK:
            if refreshed_definition:
                accounts = load_requests(self.requests_path)
                if account_id in accounts:
                    accounts[account_id] = refreshed_definition
                    save_requests(self.requests_path, accounts)
            if result["ok"]:
                cached_results = load_results(self.results_path)
                cached_results[account_id] = result
                save_results(self.results_path, cached_results)

    def stream_refresh(self, run, targets):
        """Send each account result as one NDJSON line as soon as it finishes."""
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        connected = True
        with ThreadPoolExecutor(max_workers=max(1, min(REFRESH_WORKERS, len(targets)))) as pool:
            for future in as_completed([pool.submit(run, target) for target in targets]):
                account_id, result = future.result()
                if not connected:
                    continue
                line = json.dumps({"id": account_id, **result}, ensure_ascii=False) + "\n"
                try:
                    self.wfile.write(line.encode("utf-8"))
                    self.wfile.flush()
                except OSError:
                    # The browser left; keep persisting the remaining results.
                    connected = False

    def send_json(self, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    os.chdir("/srv")
    server = ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "80"))), DashboardHandler)
    server.serve_forever()
