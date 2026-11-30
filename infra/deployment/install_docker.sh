#!/usr/bin/env bash
set -euo pipefail

if [[ "$(uname -s)" != Linux ]]; then
  printf '%s\n' 'Run this installer on the Debian/Ubuntu VM, not your Mac.' >&2
  exit 1
fi

source /etc/os-release
case "$ID" in
  debian|ubuntu) ;;
  *) printf 'Unsupported distribution: %s\n' "$ID" >&2; exit 1 ;;
esac

sudo -n true
sudo -n apt-get update
sudo -n env DEBIAN_FRONTEND=noninteractive apt-get install -y ca-certificates curl git
sudo -n install -m 0755 -d /etc/apt/keyrings
sudo -n curl -fsSL "https://download.docker.com/linux/$ID/gpg" -o /etc/apt/keyrings/docker.asc
sudo -n chmod a+r /etc/apt/keyrings/docker.asc
printf 'deb [arch=%s signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/%s %s stable\n' \
  "$(dpkg --print-architecture)" "$ID" "${UBUNTU_CODENAME:-$VERSION_CODENAME}" \
  | sudo -n tee /etc/apt/sources.list.d/docker.list >/dev/null
sudo -n apt-get update
sudo -n env DEBIAN_FRONTEND=noninteractive apt-get install -y \
  docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo -n systemctl enable --now docker
sudo -n usermod -aG docker "$(id -un)"
sudo -n docker version
sudo -n docker compose version
printf '%s\n' 'Docker installed. Reconnect SSH to use Docker without sudo.' \
  'Membership in the docker group grants root-equivalent access.'