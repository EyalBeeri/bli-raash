"""One-time setup to export an Antigravity CLI (`agy`) subscription token to GitHub Actions secrets.

Equivalent to `claude setup-token` + `gh secret set`, using WSL Ubuntu so the generated file-backed
credential bundle matches GitHub Actions (`ubuntu-latest`, headless Linux without D-Bus keyring):

1. Runs `agy` in an isolated clean Linux `$HOME` inside WSL (`DBUS_SESSION_BUS_ADDRESS=""`).
2. Prompts you to open the official `antigravity.google/oauth-callback` Google sign-in URL and paste the code.
3. Verifies the archived credential bundle in a second fresh Linux `$HOME` (`USER=runner`, `</dev/null`)
   against a live headless `agy -p` call so we know 100% it works non-interactively before uploading.
4. Uploads the verified base64 bundle straight to `gh secret set AGY_AUTH_BUNDLE --repo EyalBeeri/bli-raash`
   without ever printing the secret.

Usage:
  python setup_agy_token.py
"""
import subprocess
import sys

REPO = "EyalBeeri/bli-raash"
SECRET_NAME = "AGY_AUTH_BUNDLE"

WSL_SCRIPT = r"""#!/usr/bin/env bash
set -euo pipefail

AGY="$HOME/.local/bin/agy"
if [ ! -x "$AGY" ]; then
  echo "Installing Antigravity CLI (agy) in WSL..."
  curl -fsSL https://antigravity.google/cli/install.sh | bash
fi

T=$(mktemp -d)
V=$(mktemp -d)
OUT="$1"
cleanup() {
  HOME="$T" DBUS_SESSION_BUS_ADDRESS="" "$AGY" server stop >/dev/null 2>&1 || true
  HOME="$V" DBUS_SESSION_BUS_ADDRESS="" "$AGY" server stop >/dev/null 2>&1 || true
  rm -rf "$T" "$V"
}
trap cleanup EXIT

echo ""
echo "=== Step 1/2: Sign in to Antigravity CLI (headless Linux profile) ==="
echo "Open the Google URL printed below, sign in with your Antigravity subscription account,"
echo "and paste the authorization code back here:"
echo ""

HOME="$T" DBUS_SESSION_BUS_ADDRESS="" AGY_CLI_DISABLE_AUTO_UPDATE=true \
  "$AGY" -p "Reply with ONLY the single word OK." --model gemini-helium-low --output-format text

# Flush and stop the temporary server before archiving auth files
HOME="$T" DBUS_SESSION_BUS_ADDRESS="" "$AGY" server stop >/dev/null 2>&1 || true

tar -czf - -C "$T" \
  --exclude='./.cache' \
  --exclude='*.log' \
  --exclude='*.sock' \
  --exclude='*.pid' \
  --exclude='*.lock' \
  --exclude='*.db' \
  --exclude='*.db-*' \
  --exclude='*/builtin' \
  --exclude='*/builtin/*' \
  --exclude='*/cache' \
  --exclude='*/cache/*' \
  --exclude='*/implicit' \
  --exclude='*/implicit/*' \
  --exclude='*/log' \
  --exclude='*/log/*' \
  --exclude='*/logs' \
  --exclude='*/logs/*' \
  --exclude='*/updater' \
  --exclude='*/updater/*' \
  --exclude='*/brain' \
  --exclude='*/brain/*' \
  --exclude='*/conversations' \
  --exclude='*/conversations/*' \
  --exclude='*/sidecar_data' \
  --exclude='*/sidecar_data/*' \
  --exclude='*/projects' \
  --exclude='*/projects/*' \
  . | base64 -w0 > "$OUT"
chmod 600 "$OUT"

echo ""
echo "=== Step 2/2: Verifying headless restore in a fresh runner-like HOME ==="
base64 -d < "$OUT" | tar -xzf - -C "$V"
VERIFY_JSON=$(HOME="$V" USER=runner LOGNAME=runner DBUS_SESSION_BUS_ADDRESS="" AGY_CLI_DISABLE_AUTO_UPDATE=true \
  "$AGY" -p "Reply with ONLY the single word OK." --model gemini-helium-low --output-format json </dev/null)

if ! printf '%s' "$VERIFY_JSON" | grep -q '"status"[[:space:]]*:[[:space:]]*"SUCCESS"'; then
  echo "Verification failed: $VERIFY_JSON" >&2
  rm -f "$OUT"
  exit 1
fi
echo "Headless verification succeeded!"
"""


def main():
    # Write helper script with Unix LF endings inside WSL /tmp (keeps stdin attached to terminal for code paste).
    prep = subprocess.run(
        ["wsl", "-d", "Ubuntu", "--", "bash", "-c",
         "cat > /tmp/bli_agy_setup.sh && chmod 700 /tmp/bli_agy_setup.sh && bash -n /tmp/bli_agy_setup.sh"],
        input=WSL_SCRIPT.replace("\r\n", "\n").encode("utf-8"),
    )
    if prep.returncode != 0:
        sys.exit("Failed to prepare WSL helper script (is WSL Ubuntu available?).")

    bundle_path = "/tmp/bli_agy_bundle.b64"
    try:
        rc = subprocess.call(["wsl", "-d", "Ubuntu", "--", "bash", "/tmp/bli_agy_setup.sh", bundle_path])
        if rc != 0:
            sys.exit(rc)

        read_proc = subprocess.run(
            ["wsl", "-d", "Ubuntu", "--", "cat", bundle_path],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        bundle = read_proc.stdout.strip()
        if not bundle:
            sys.exit("Empty auth bundle; aborting.")
    finally:
        subprocess.run(
            ["wsl", "-d", "Ubuntu", "--", "rm", "-f", "/tmp/bli_agy_setup.sh", bundle_path],
            check=False,
        )

    print(f"\nUploading {SECRET_NAME} ({len(bundle)} bytes) to {REPO} via gh...")
    up = subprocess.run(["gh", "secret", "set", SECRET_NAME, "--repo", REPO],
                        input=bundle, text=True, encoding="utf-8")
    if up.returncode != 0:
        sys.exit(up.returncode)
    print(f"Done! {SECRET_NAME} is set on {REPO} (secret was never printed).")


if __name__ == "__main__":
    main()
