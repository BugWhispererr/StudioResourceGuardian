# Security policy

## Reporting a vulnerability

Please report suspected vulnerabilities **privately** through GitHub's *Report a vulnerability* button on the
repository's **Security** tab (private vulnerability reporting). Do not open a public issue for security problems.
Include the version or commit, your WSL/Windows versions, steps to reproduce, and the impact you expect.
You should get an acknowledgement within 7 days. Fixes are released as soon as they are ready, with credit if you want it.

## Supported versions

Only the latest release receives security fixes.

## Threat model and known limits

Studio Resource Guardian is a **single-user local tool**. Keep these properties in mind:

- **The dashboard has no authentication.** It binds to `127.0.0.1` only. Any process or user who can reach that port
  can pause the queue, change modes, trigger a cleanup pass, and start or stop registered apps. On WSL2, Windows
  processes can reach it through localhost forwarding. Do not expose the port (no `0.0.0.0` binding, no port proxy,
  no tunnel). Mutating requests need an `X-SG: 1` header. This is a cross-site request mitigation, **not**
  authentication.
- **Registered control scripts run with your privileges.** Register only scripts you trust. The config file is code.
- **CDP sessions are powerful.** Anyone who can connect to a lease's port can control that browser. Ports bind to
  loopback, and Chrome's websocket origin check stays on (no `--remote-allow-origins=*`), so web pages cannot connect.
  Local programs can. Leases end at their TTL.
- **Process cleanup is not a security boundary.** It is guarded against PID reuse by re-reading the live name and
  command line, but races are possible. Enforcement is off by default (`dry_run = true`).
- **State can contain sensitive data.** Job command lines, working directories and audit entries are stored in the
  state directory (created with mode 0700). Never publish a live database, log or screenshot without reviewing it.
  `redact_commands = true` hides paths in the dashboard.
- **No security settings are changed.** The guardian does not change the PowerShell execution policy, Windows
  Defender, the firewall or WSL networking, and it never starts browsers with `--no-sandbox`.

Run as a normal user. Never run the guardian as root.
