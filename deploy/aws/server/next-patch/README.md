# Next.js 16.4.5 security patch (TEST server only)

`main` and `preview` still pin Next.js 16.4.3, and `main` stays untouched. The AWS TEST server applies the November 2026
security release (https://nextjs.org/blog/november-2026-security-release) at build time:

- `BASE` is the sha256 of `package.json` + `package-lock.json` as they are on `preview` (Dec 11 2026, Next 16.4.3).
- When a release's two files match `BASE` exactly, `sync.sh` replaces them with the files here (only `next` and
  `eslint-config-next` changed to 16.4.5; lockfile regenerated with `npm install --package-lock-only`).
- When they don't match (dependencies changed on `main`), the release is built as-is ONLY if it already pins
  Next.js 16.4.5 or newer; otherwise the build is refused and the running release stays.

Checked with 16.4.5 on the preview tree: npm ci, lint (0 errors), 230/230 unit tests, production build, key pages 200.
Remove this folder once `main` itself moves to 16.4.5 or newer.
