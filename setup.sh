#!/usr/bin/env bash
set -euo pipefail

REPO_NAME="arch-repo"
OWNER="firo1919"
BASE_URL="https://github.com/${OWNER}/${REPO_NAME}/releases/download/latest"
CONF_SNIPPET="/etc/pacman.d/${REPO_NAME}.conf"
PACMAN_CONF="/etc/pacman.conf"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PUBKEY_FILE="${SCRIPT_DIR}/pubkey.asc"

if [[ ! -f "${PUBKEY_FILE}" ]]; then
  echo "Downloading pubkey.asc from release..."
  PUBKEY_FILE="$(mktemp)"
  trap 'rm -f "${PUBKEY_FILE}"' EXIT
  curl -fsSL "${BASE_URL}/pubkey.asc" -o "${PUBKEY_FILE}"
fi

KEYID="$(gpg --show-keys --with-colons "${PUBKEY_FILE}" | awk -F: '/^fpr:/ {print $10; exit}')"
if [[ -z "${KEYID}" ]]; then
  echo "Failed to extract GPG key fingerprint from ${PUBKEY_FILE}" >&2
  exit 1
fi

echo "Importing and signing repository key: ${KEYID}"
sudo pacman-key --add "${PUBKEY_FILE}"
sudo pacman-key --lsign-key "${KEYID}"

echo "Writing ${CONF_SNIPPET}"
sudo tee "${CONF_SNIPPET}" >/dev/null <<EOF
[${REPO_NAME}]
SigLevel = Required DatabaseOptional
Server = ${BASE_URL}
EOF

if ! grep -qE "^\[${REPO_NAME}\]|Include = ${CONF_SNIPPET}" "${PACMAN_CONF}"; then
  echo "Adding Include = ${CONF_SNIPPET} to ${PACMAN_CONF}"
  printf '\nInclude = %s\n' "${CONF_SNIPPET}" | sudo tee -a "${PACMAN_CONF}" >/dev/null
else
  echo "${REPO_NAME} is already configured in ${PACMAN_CONF}"
fi

echo "Syncing package databases..."
sudo pacman -Sy

echo
echo "Done! [${REPO_NAME}] is ready."
echo "You can check packages with: pacman -Sl ${REPO_NAME}"
