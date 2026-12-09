# Configuring CORS

The gateway can allow browser applications hosted on a different origin to call
the platform API. CORS is disabled by default. When enabled, Envoy applies the
policy to every route on the listener, including `/api/gateway/`,
`/api/controller/`, `/api/hub/`, and `/api/eda/`.

## Settings

| Setting | Default | Description |
|---|---|---|
| `CORS_ALLOWED_ORIGINS` | `[]` | Exact origins allowed to make browser requests. Supports `https://*.example.com` wildcards and `*` for all origins. Up to 100 entries. |
| `CORS_ALLOWED_ORIGIN_REGEXES` | `[]` | RE2-compatible regular expressions matched against the browser `Origin` header. Up to 50 entries. |
| `CORS_ALLOW_ALL_ORIGINS` | `False` | Allows every origin. Intended for testing or fully trusted environments. |
| `CORS_ALLOW_CREDENTIALS` | `False` | Sends `Access-Control-Allow-Credentials: true`. Use only when the browser application needs cookies. |

The four settings are available in the gateway settings UI under
**Configuration**. They can also be set in the gateway settings file or through
the operator's `extra_settings`.

## Operator configuration

Use a YAML list for list settings. Do not pass a JSON string, because the
operator writes the value into the gateway `settings.py` file.

```yaml
spec:
  extra_settings:
    - setting: CORS_ALLOWED_ORIGINS
      value:
        - https://app.example.com
        - https://admin.example.com
    - setting: CORS_ALLOWED_ORIGIN_REGEXES
      value:
        - '^https://([a-z0-9-]+\.)*example\.com$'
```

## Settings file configuration

For a non-operator deployment, add the values to the gateway settings file:

```python
CORS_ALLOWED_ORIGINS = [
    "https://app.example.com",
    "https://*.example.com",
]
CORS_ALLOWED_ORIGIN_REGEXES = [
    r"^https://([a-z0-9-]+\.)*example\.com$",
]
```

## Regex behavior

`CORS_ALLOWED_ORIGIN_REGEXES` uses the same prefix matching as
`django-cors-headers`. A value such as `http://localhost/*` matches
`http://localhost` and `http://localhost:8000`. Anchor a pattern with `^` and
`$` when you need an exact match.

Patterns must be compatible with Envoy's RE2 engine. Lookarounds,
backreferences, conditional groups, and possessive quantifiers are rejected
when the setting is saved. Repetition counts above 1000, nested repetition
whose counts multiply above 1000, and patterns that would compile to more than
10000 RE2 instructions are also rejected, because Envoy would refuse the
listener update.

Patterns are also checked with Python's `re` module. A few expressions that RE2
supports, such as `\p{L}`, are rejected for that reason, and POSIX classes such
as `[[:alpha:]]` are rejected with an explicit message; use explicit ranges
instead.

Prefer `CORS_ALLOWED_ORIGINS` for exact hosts. Regexes are more flexible, but an
unanchored pattern can match more origins than intended.

Default ports (`443` for HTTPS and `80` for HTTP) are normalized away for exact
origins, matching the way browsers send the `Origin` header. A wildcard origin
with a non-default port must be written as a regular expression.

A wildcard such as `https://*.example.com` matches subdomains at any depth
(`https://a.example.com` and `https://a.b.example.com`) but not the bare
`https://example.com`. Add the bare origin separately if it needs access.

## Applying changes

Changes made through the gateway settings UI do not require a Gateway or Envoy
restart. The gateway clears its cached Envoy listener configuration, and Envoy
applies the new policy on its next xDS poll. The proxy configuration in this
repository sets that poll interval to 60 seconds, so allow up to a minute for a
change to take effect.

Changes made through operator `extra_settings` or a settings file require a
Gateway restart, as with other settings-file changes. The gateway stores the
active CORS policy with its cached Envoy listener configuration and rebuilds
the listener when the policy changes, so the new policy is served on Envoy's
next xDS poll after the restart.

## Security notes

- CORS controls which browser origins may read responses. It does not replace
  authentication or authorization.
- Leave CORS disabled unless a browser application needs cross-origin access.
- When CORS is disabled, the gateway does not add CORS headers and leaves
  `Access-Control-*` headers returned by proxied services unchanged. When a CORS
  policy is active, the gateway removes `Access-Control-*` headers from proxied
  responses and applies the configured policy.
- Use `CORS_ALLOW_ALL_ORIGINS` only for testing or in a fully trusted
  environment.
- Do not enable `CORS_ALLOW_ALL_ORIGINS` and `CORS_ALLOW_CREDENTIALS` together
  outside a trusted test environment. That combination lets any website make
  credentialed requests and read the responses.
- Session-authenticated cookie clients need both
  `CORS_ALLOW_CREDENTIALS = True` and matching entries in
  `CSRF_TRUSTED_ORIGINS`. Token- or Basic-authenticated clients do not need
  CSRF trusted origins.
- Browser requests made directly to the Django process on port 8000 are outside
  the supported gateway path. Production browser traffic should go through
  Envoy.
