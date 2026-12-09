import ipaddress
import re
from typing import Optional
from urllib.parse import urlparse

from ansible_base.lib.utils.validation import validate_domain_name

"""
General utilities that can be called on all requests
"""


def from_proxy(request) -> bool:
    "Return true if request claims to be from a proxy"
    return "HTTP_X_TRUSTED_PROXY" in request.META


def _validate_url_structure(parts, value: str) -> Optional[str]:
    """Validate basic URL structure for CSRF origins."""
    # Django 4.0+ requires scheme to be present
    if parts.scheme not in ["https", "http"]:
        return f"The origin must start with either http:// or https://. Got: {value}"

    # Network location (domain) must be present
    if not parts.netloc:
        return f"The hostname should not be empty. Got: {value}"

    # URLs must not have a path, query, or fragment
    if parts.path not in ("", "/"):
        return f"The origin must include only the scheme and hostname (no path). Got: {value}"

    if parts.query:
        return f"The origin must not include query parameters. Got: {value}"

    if parts.fragment:
        return f"The origin must not include fragments. Got: {value}"

    return None


def _validate_wildcard_domain(netloc: str, value: str) -> Optional[str]:
    """Validate wildcard domain patterns for CSRF origins."""
    # Wildcard must be at the start and followed by a dot
    if not netloc.startswith("*."):
        return f"wildcard must be at the start of the domain and followed by a dot (e.g., '*.example.com'). Got: {value}"

    # Check that there's a valid domain after the wildcard
    domain_part = netloc[2:]  # Remove "*."
    if not domain_part:
        return f"wildcard domain must have a valid domain after '*.'. Got: {value}"

    # Ensure no additional wildcards
    if "*" in domain_part:
        return f"only one wildcard at the beginning is allowed. Got: {value}"

    # Wildcards should not be used with IP addresses
    try:
        ipaddress.ip_address(domain_part)
        return f"wildcards cannot be used with IP addresses. Got: {value}"
    except ValueError:
        # Not an IP address, validate as domain name
        # For wildcard domains, we need at least a valid TLD structure
        # Special case: localhost is allowed even without dots
        if "." not in domain_part and domain_part.lower() != 'localhost':
            return f"wildcard domain must have a valid domain after '*.'. Got: {value}"

        # Special case: localhost is always valid for wildcards
        if domain_part.lower() != 'localhost' and not validate_domain_name(domain_part):
            return f"invalid domain name after wildcard: '{domain_part}'. Got: {value}"

    return None


def _validate_regular_hostname(hostname: str, value: str) -> Optional[str]:
    """Validate regular (non-wildcard) hostnames for CSRF origins."""
    if not hostname:
        return None

    # Check if it's an IP address (IPv4 or IPv6)
    try:
        ipaddress.ip_address(hostname)
        # It's an IP address, which is valid
        return None
    except ValueError:
        # Not an IP address, validate as domain name
        # Handle special case of localhost
        if hostname.lower() != 'localhost' and not validate_domain_name(hostname):
            return f"invalid domain name: '{hostname}'. Got: {value}"

    return None


def check_csrf_origin(value: str) -> Optional[str]:
    """
    Checks a CSRF Trusted Origin to see if its valid according to Django 4.2+ requirements.

    Valid values include:
        * - Any origin (for development only)
        https://example.com - A specific server
        https://*.example.com - A group of subdomains on a domain
        http://localhost:8000 - localhost with port number
        https://127.0.0.1 - IPv4 address
        https://192.168.1.1:8080 - IPv4 address with port
        https://[::1] - IPv6 address
        https://[2001:db8::1]:8080 - IPv6 address with port

    Invalid conditions include:
        - Missing or non http[s] scheme (required since Django 4.0+)
        - Having a path, query, or fragment on the URL
        - Missing a net location (domain)
        - Invalid wildcard placement (must be at start of netloc)
        - Wildcards used with IP addresses
        - Being unable to parse the value as a URL
    """
    # Handle non-string types first
    if not isinstance(value, str):
        return f"Unable to parse this as a URL. Got: {value}. Error: Expected string type"

    # Handle the special case of "*" for development environments
    if value == "*":
        return None

    try:
        parts = urlparse(value)

        # Validate basic URL structure
        structure_error = _validate_url_structure(parts, value)
        if structure_error:
            return structure_error

        # Validate hostname based on whether it contains wildcards
        if "*" in parts.netloc:
            return _validate_wildcard_domain(parts.netloc, value)
        else:
            return _validate_regular_hostname(parts.hostname, value)

    except Exception as e:
        return f"Unable to parse this as a URL. Got: {value}. Error: {str(e)}"


CORS_REGEX_MAX_LENGTH = 1024
CORS_MAX_ORIGINS = 100
CORS_MAX_ORIGIN_REGEXES = 50
CORS_RE2_MAX_PROGRAM_SIZE = 10000
CORS_RE2_MAX_REPEAT_COUNT = 1000

# Envoy uses RE2 for its CORS origin matchers. Python's re module accepts a
# few constructs that RE2 does not, so reject them before a value can reach
# the xDS response and make Envoy reject the listener update.
_CORS_UNSUPPORTED_REGEX_PATTERNS = (
    ("(?=", "lookahead assertions are not supported"),
    ("(?!", "negative lookahead assertions are not supported"),
    ("(?<=", "lookbehind assertions are not supported"),
    ("(?<!", "negative lookbehind assertions are not supported"),
    ("(?>", "atomic groups are not supported"),
    ("(?#", "inline comments are not supported"),
    ("(?(", "conditional groups are not supported"),
    ("(?P=", "named backreferences are not supported"),
    ("[[:", "POSIX character classes are not supported; use explicit ranges"),
    ("\\N{", "named Unicode escapes are not supported"),
    ("\\u", "\\u escapes are not supported; use a literal character or a supported escape"),
    ("\\U", "\\U escapes are not supported; use a literal character or a supported escape"),
    ("\\K", "\\K is not supported"),
    ("\\Z", "\\Z is not supported; use $ instead"),
)
_CORS_BACKREFERENCE_RE = re.compile(r"(\\+)([1-9])")
_CORS_REPETITION_RE = re.compile(r"\{(\d+)(?:,(\d*))?\}")
_CORS_UNSUPPORTED_INLINE_FLAGS_RE = re.compile(r"\(\?[aiLmsux-]*[xaLuU]")


def check_cors_origin(value: str) -> Optional[str]:
    """Validate an origin that will be used for a CORS allow-list entry."""
    error = check_csrf_origin(value)
    if error:
        return error

    if value == "*":
        return None

    try:
        parts = urlparse(value)
        # Accessing port validates that a supplied port is numeric and in range.
        parts.port
        if parts.username or parts.password:
            return f"The origin must not include user information. Got: {value}"
    except Exception as e:
        return f"Unable to parse this as a URL. Got: {value}. Error: {str(e)}"

    return None


def _cors_contains_unescaped(value: str, token: str) -> bool:
    """Return True when token appears without an odd run of backslashes before it."""
    index = value.find(token)
    while index != -1:
        if not _is_escaped(value, index):
            return True
        index = value.find(token, index + 1)
    return False


def _is_escaped(value: str, index: int) -> bool:
    """Return True when the character at index is escaped by a backslash."""
    backslashes = 0
    index -= 1
    while index >= 0 and value[index] == "\\":
        backslashes += 1
        index -= 1
    return backslashes % 2 == 1


def _cors_repeat_count(match: re.Match) -> int:
    upper = match.group(2)
    return int(upper) if upper else int(match.group(1))


CORS_NEGATED_CLASS_COST = 16


def _cors_class_end(value: str, index: int) -> tuple[int, int]:
    """Return the index past a class and its estimated RE2 instruction cost.

    RE2 compiles roughly one instruction per byte range in a class, so a large
    class is not a single atom. Count ranges and single characters. A negated
    class expands to many UTF-8 ranges, so give it a conservative floor.
    """
    index += 1
    length = len(value)
    negated = index < length and value[index] == "^"
    cost = 0
    while index < length and value[index] != "]":
        if value[index] == "\\":
            cost += 1
            index += 2
        elif index + 2 < length and value[index + 1] == "-" and value[index + 2] != "]":
            cost += 1
            index += 3
        else:
            cost += 1
            index += 1
    if negated:
        cost = max(cost, CORS_NEGATED_CLASS_COST)
    return index + 1, max(cost, 1)


def _cors_group_repeat(value: str, index: int) -> tuple[int, int]:
    """Return the repeat count and next index after a closing parenthesis."""
    match = _CORS_REPETITION_RE.match(value, index)
    if match:
        return _cors_repeat_count(match), match.end()
    if index < len(value) and value[index] in "*+?":
        return 1, index + 1
    return 1, index


def _cors_class_escape_error(value: str) -> Optional[str]:
    """Reject escapes RE2 does not accept inside a character class."""
    index = 0
    length = len(value)
    while index < length:
        if value[index] == "\\":
            index += 2
            continue
        if value[index] != "[":
            index += 1
            continue
        end, _ = _cors_class_end(value, index)
        body = value[index + 1 : end - 1]
        position = body.find("b")
        while position != -1:
            if _is_escaped(body, position):
                return f"\\b is not supported inside a character class; use \\x08. Got: {value}"
            position = body.find("b", position + 1)
        index = end
    return None


def _cors_pattern_tokens(value: str) -> list[tuple[str, int]]:
    """Split a pattern into atoms, groups, and repetition counts."""
    tokens = []
    index = 0
    length = len(value)
    while index < length:
        char = value[index]
        if char == "\\":
            tokens.append(("atom", CORS_NEGATED_CLASS_COST if value[index + 1 : index + 2] in ("D", "S", "W") else 1))
            index += 2
        elif char == "[":
            index, cost = _cors_class_end(value, index)
            tokens.append(("atom", cost))
        elif char == "(":
            tokens.append(("open", 1))
            index += 1
        elif char == ")":
            repeat, index = _cors_group_repeat(value, index + 1)
            tokens.append(("close", repeat))
        elif char == "{":
            match = _CORS_REPETITION_RE.match(value, index)
            if match:
                tokens.append(("repeat", _cors_repeat_count(match)))
                index = match.end()
            else:
                tokens.append(("atom", 1))
                index += 1
        else:
            tokens.append(("atom", 1))
            index += 1
    return tokens


def _cors_close_group(stack: list[dict], repeat: int, value: str) -> Optional[str]:
    frame = stack.pop() if len(stack) > 1 else stack[-1]
    nested = max(frame["repeat"], 1) * repeat
    if nested > CORS_RE2_MAX_REPEAT_COUNT:
        return f"Nested repetition counts above {CORS_RE2_MAX_REPEAT_COUNT} are not supported. Got: {value}"
    stack[-1]["repeat"] = max(stack[-1]["repeat"], nested)
    stack[-1]["size"] += max(frame["size"], 1) * repeat
    return None


def _cors_apply_repeat(frame: dict, repeat: int, value: str) -> Optional[str]:
    if repeat > CORS_RE2_MAX_REPEAT_COUNT:
        return f"Repetition counts above {CORS_RE2_MAX_REPEAT_COUNT} are not supported. Got: {value}"
    frame["repeat"] = max(frame["repeat"], repeat)
    frame["size"] += frame.get("last", 1) * max(repeat - 1, 0)
    return None


def _cors_expansion_error(value: str) -> Optional[str]:
    """Reject repetition that RE2 cannot compile or that Envoy would reject.

    RE2 unrolls counted repetition, so repeating a group multiplies the size
    of everything inside it. Envoy rejects a matcher whose compiled RE2
    program exceeds google_re2.max_program_size, which fails the whole
    listener update, so estimate the compiled size here and keep it under the
    same limit used in the matcher. RE2 also rejects a repeat count above
    1000, including counts multiplied through nesting.
    """
    # Each frame tracks the estimated instruction count of its body and the
    # largest repeat count applied to anything inside it.
    stack = [{"size": 0, "repeat": 1, "last": 1}]
    for kind, repeat in _cors_pattern_tokens(value):
        if kind == "open":
            stack.append({"size": 0, "repeat": 1, "last": 1})
            continue
        if kind == "close":
            error = _cors_close_group(stack, repeat, value)
        elif kind == "repeat":
            error = _cors_apply_repeat(stack[-1], repeat, value)
        else:
            stack[-1]["size"] += repeat
            stack[-1]["last"] = repeat
            error = None
        if error:
            return error

    if stack[0]["size"] > CORS_RE2_MAX_PROGRAM_SIZE:
        return f"The regular expression expands to more than {CORS_RE2_MAX_PROGRAM_SIZE} RE2 instructions. Got: {value}"
    return None


def _cors_backreference_error(value: str) -> Optional[str]:
    for match in _CORS_BACKREFERENCE_RE.finditer(value):
        if len(match.group(1)) % 2 == 1:
            return f"Backreferences are not supported in CORS regular expressions. Got: {value}"
    return None


def _has_unescaped_possessive_quantifier(value: str) -> bool:
    index = 0
    length = len(value)
    while index < length:
        char = value[index]
        if char == "\\":
            index += 2
            continue
        if char == "[":
            index, _ = _cors_class_end(value, index)
            continue
        if char == "+" and index and value[index - 1] in "*+?" and not _is_escaped(value, index - 1):
            return True
        if char == "{":
            match = _CORS_REPETITION_RE.match(value, index)
            if match and match.end() < length and value[match.end()] == "+":
                return True
        index += 1
    return False


def check_cors_regex(value: str) -> Optional[str]:
    """Validate a CORS origin regex that Envoy's RE2 matcher can compile."""
    if not isinstance(value, str):
        return f"Unable to parse this as a regular expression. Got: {value}. Error: Expected string type"

    if not value:
        return "The regular expression must not be empty."

    if len(value) > CORS_REGEX_MAX_LENGTH:
        return f"The regular expression must be {CORS_REGEX_MAX_LENGTH} characters or fewer."

    if any(ord(character) < 32 for character in value):
        return "The regular expression must not contain control characters."

    for pattern, reason in _CORS_UNSUPPORTED_REGEX_PATTERNS:
        if _cors_contains_unescaped(value, pattern):
            return f"Unsupported regular expression construct: {reason}. Got: {value}"

    if _CORS_UNSUPPORTED_INLINE_FLAGS_RE.search(value):
        return f"Unsupported inline regular expression flags; supported flags are i, m, and s. Got: {value}"

    class_escape_error = _cors_class_escape_error(value)
    if class_escape_error:
        return class_escape_error

    expansion_error = _cors_expansion_error(value)
    if expansion_error:
        return expansion_error

    backreference_error = _cors_backreference_error(value)
    if backreference_error:
        return backreference_error

    if _has_unescaped_possessive_quantifier(value):
        return f"Possessive quantifiers are not supported in CORS regular expressions. Got: {value}"

    try:
        re.compile(value)
    except (re.error, RecursionError) as e:
        return f"Invalid regular expression: {e}. Got: {value}"

    return None
