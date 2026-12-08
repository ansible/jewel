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
when the setting is saved.

Prefer `CORS_ALLOWED_ORIGINS` for exact hosts. Regexes are more flexible, but an
unanchored pattern can match more origins than intended.

Default ports (`443` for HTTPS and `80` for HTTP) are normalized away for exact
origins, matching the way browsers send the `Origin` header. A wildcard origin
with a non-default port must be written as a regular expression.

## Applying changes

Changes made through the gateway settings UI do not require a Gateway or Envoy
restart. The gateway clears its cached Envoy listener configuration, and Envoy
applies the new policy on its next xDS poll. The operator polling interval is
about five seconds. A change might not be visible for one poll interval.

Changes made through operator `extra_settings` or a settings file follow the
existing operator or service restart behavior.

## Security notes

- CORS controls which browser origins may read responses. It does not replace
  authentication or authorization.
- Leave CORS disabled unless a browser application needs cross-origin access.
- Use `CORS_ALLOW_ALL_ORIGINS` only for testing or in a fully trusted
  environment.
- Cookie-based cross-origin clients need both `CORS_ALLOW_CREDENTIALS = True`
  and matching entries in `CSRF_TRUSTED_ORIGINS`.
- Browser requests made directly to the Django process on port 8000 are outside
  the supported gateway path. Production browser traffic should go through
  Envoy.
