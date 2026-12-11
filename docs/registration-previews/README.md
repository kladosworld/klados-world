# Public registration previews

Local synthetic PostgreSQL17/Windows Edge previews only; no live registrations or
production operations. Public Join is shown at desktop/mobile sizes. The private
development console (optional password mode; production auto-opens through the
SSH/Unix-socket shortcut) shows a synthetic pending profile (including deliberately hostile literal
markup to verify text-only rendering); no real identity, token or password appears.

- [Join desktop](join-desktop.png)
- [Join mobile](join-mobile.png)
- [Private console desktop](private-admin-desktop.png)
- [Private console mobile](private-admin-mobile.png)

The browser regression uses the official HTTP client to register without an
invitation, checks pending read-only status, then approves the exact profile and
verified owner through the private console. Credentials are absent from browser
storage and password fields clear immediately. Public-page navigation generates
no mutation. Private markup is text, never executable HTML.

Focused new PostgreSQL acceptance:19passed (21.24s); current public/browser/client
compatibility evidence is recorded in the PR and final exact-head CI. Native/Docker
evidence is not inferred from Windows tests. The canonical client separately
passes the real Windows DPAPI test (3pass,1POSIX-onlyskip).

The deployment compatibility delta adds strict UDS-only production transport,
signed CSRF sessions, exact Host/Origin checks and trusted-proxy IP extraction.
Its focused acceptance passed 23 tests on Windows; the real Unix-socket and
POSIX directory-permission test is a mandatory native Linux case.
