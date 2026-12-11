# Security policy

## Supported versions

Security fixes are considered for the latest published release of this open-source App tree (currently **1.2**).

## Reporting a vulnerability

Please report security issues through **GitHub Private vulnerability reporting** on
[JSAUX-Open-Source/JSAUX-E-INK](https://github.com/JSAUX-Open-Source/JSAUX-E-INK/security/advisories/new).

Do **not** open a public Issue, Discussion, or pull request that discloses an unfixed vulnerability.

If Private vulnerability reporting is unavailable to you, contact JSAUX through the official channels listed on [jsaux.com](https://jsaux.com/) and mark the message as a security report.

## Scope notes

This repository is the **host App** only. Chip firmware and OTA flashing are not shipped here; see [PROPRIETARY.md](./PROPRIETARY.md).

## Local daemon API

The daemon listens on `127.0.0.1:39062` only and requires authorization:

- Every request except `GET /v1/health` must send the header `X-JSAUX-EINK-Token`
  with the contents of `~/homebrew/settings/jsaux-eink-display/daemon.token`
  (file mode `0600`). The token is regenerated each time the daemon starts.
- The `Host` header must be `127.0.0.1:39062`, `localhost:39062` or `[::1]:39062`.
- Requests carrying an `Origin` header (i.e. from web pages) are rejected.
- RPC bodies must be `application/json`.

Local scripts that call the API must read the token file and retry once after an
HTTP 401 (daemon restart).
