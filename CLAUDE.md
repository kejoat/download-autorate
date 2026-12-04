# download-autorate

Latency-based controller that moves the global speed limits of qBittorrent and SABnzbd with the line's current
capacity. Overview, settings and deployment are in README.md. Code: `app/download_autorate.py` (single file: config,
TCP-handshake delay probes, clients, controller, CLI), tests in `tests/` (`python -m unittest discover -s tests -v`).

## Rules

- **This repository is meant to be public.** Never commit secrets or details of a private network: no IP addresses
  other than public reflectors and documentation ranges (192.0.2.0/24), no MAC addresses, user or device names,
  e-mail addresses, host-specific paths or personal setup notes. Examples stay generic (`/mnt/POOL/...`).
  Private notes go to `CLAUDE.local.md`, the owner's YAML to `compose.local.yaml` (both git-ignored).
- Before every commit, check the staged diff for leaks (private IP ranges, MACs, e-mail addresses, keys).
- Never print API keys or passwords; `redacted_config()` shows them as `set`.
- Changing a real client's limits is fine only in the deployed app (owner's decision via `DRY_RUN`). For ad-hoc checks
  use `--check-clients` (read-only), `--probe` or the unit tests.
- Standard library only; the code must run on the stock `python:3.13-alpine` image.

## Git workflow

- No direct commits to `main` after the initial commit. One branch per change: `feat/…`, `fix/…`, `docs/…`, `test/…`.
- Conventional Commits in English, imperative, subject ≤ 72 characters, body explains why.
- Show the changes to the owner and wait for an OK before committing.
