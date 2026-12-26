#!/usr/bin/env bash
# ---
# relationships:
#   implements: package-repository-publishing
# ---

set -euo pipefail

rendered="$1" package="$2" version="$3" binary="$4"
action="$(dirname -- "$0")/../.github/actions/submit-linux-packages"
arch_image="$(docker build --pull --quiet --file "$action/arch.Dockerfile" "$action")"
container=
stop_system() {
  if [[ -n "$container" ]]; then
    docker rm -f "$container" >/dev/null
  fi
}
trap stop_system EXIT

# Same base packages and systemd boot as the release chain's served AUR check.
start_system() {
  local status attempt
  stop_system
  container="$(docker run --detach --privileged --cgroupns=private \
    --tmpfs /run --tmpfs /run/lock "$arch_image" /sbin/init)"
  for ((attempt=0; attempt<60; attempt++)); do
    status="$(docker exec "$container" systemctl is-system-running 2>/dev/null || true)"
    if [[ "$status" == running || "$status" == degraded ]]; then
      return
    fi
    sleep 1
  done
  echo "The Arch test system did not finish booting systemd ($status)." >&2
  docker logs "$container" >&2
  return 1
}

check_install() {
  local installed name full upstream owner
  installed="$(docker exec "$container" pacman -Q -- "$package")"
  read -r name full <<<"$installed"
  upstream="${full#*:}"
  upstream="${upstream%-*}"
  if [[ "$name" != "$package" || "$upstream" != "$version" ]]; then
    echo "pacman installed $installed, expected $package at pkgver $version." >&2
    return 1
  fi
  owner="$(docker exec "$container" pacman -Qqo -- "/usr/bin/$binary")"
  if [[ "$owner" != "$package" ]]; then
    echo "/usr/bin/$binary is owned by $owner, expected $package." >&2
    return 1
  fi
}

# pacman exits 0 when a package's install script fails, so its message decides.
# It writes "error: " and the message in two steps, and Docker can put the
# script's own output between them, so only the message itself is matched.
install_candidate() {
  local output
  if ! output="$(docker exec --env LC_ALL=C.UTF-8 "$container" pacman -U --noconfirm -- "$1" 2>&1)"; then
    printf '%s\n' "$output" >&2
    return 1
  fi
  printf '%s\n' "$output"
  if grep -Eq 'command (failed to execute correctly|terminated by signal)' <<<"$output"; then
    echo "An install script of $package $version failed on Arch. pacman reported success; its output is above." >&2
    return 1
  fi
}

start_system
candidate=/home/builder/candidate
docker exec "$container" install -d -o builder -g builder "$candidate"
docker cp "$rendered/." "$container:$candidate"
docker exec "$container" chown -R builder:builder "$candidate"
docker exec --user builder --workdir "$candidate" "$container" makepkg --syncdeps --noconfirm
package_file="$(docker exec --user builder --workdir "$candidate" "$container" makepkg --packagelist)"
candidate_info="$(docker exec "$container" pacman -Qp -- "$package_file")"
candidate_version="${candidate_info#* }"
install_candidate "$package_file"
check_install
echo "Installed $package $candidate_version and verified it owns /usr/bin/$binary."

candidate_file="$rendered/${package_file##*/}"
docker cp "$container:$package_file" "$candidate_file"
start_system
published=/home/builder/published
for attempt in 1 2 3 4; do
  if reason="$(docker exec --user builder "$container" git clone --depth 1 -- \
      "https://aur.archlinux.org/$package.git" "$published" 2>&1)"; then
    break
  fi
  if [[ "$attempt" == 4 ]]; then
    echo "Cannot read AUR package $package after four attempts. $reason" >&2
    exit 1
  fi
  sleep "$attempt"
done
if ! docker exec "$container" git -c safe.directory="$published" -C "$published" \
    rev-parse --verify HEAD >/dev/null 2>&1; then
  echo "The AUR has no published $package to upgrade."
  exit 0
fi

published_info="$(docker exec "$container" cat "$published/.SRCINFO")"
published_version="$(awk '
  $1 == "epoch" { epoch = $3 ":" }
  $1 == "pkgver" { version = $3 }
  $1 == "pkgrel" { release = $3 }
  END { print epoch version "-" release }
' <<<"$published_info")"
comparison="$(docker exec "$container" vercmp "$published_version" "$candidate_version")"
if [[ "$comparison" == 1 ]]; then
  echo "The AUR has newer $package $published_version than the candidate $candidate_version." >&2
  exit 1
fi
# A source that is gone or altered leaves nothing to upgrade from. Any other
# failed download says nothing about that, so it fails the check.
for attempt in 1 2 3 4; do
  if reason="$(docker exec --user builder --workdir "$published" "$container" \
      makepkg --verifysource --noconfirm 2>&1)"; then
    break
  fi
  if ! grep -q '^curl: ([0-9]' <<<"$reason" || grep -Eq 'returned error: 4(04|10)' <<<"$reason"; then
    break
  fi
  if [[ "$attempt" == 4 ]]; then
    echo "Cannot download the published $package $published_version after four attempts. $reason" >&2
    exit 1
  fi
  sleep "$attempt"
done
if ! reason="$(docker exec --user builder --workdir "$published" "$container" \
    makepkg --syncdeps --install --noconfirm 2>&1)"; then
  printf 'Published AUR package %s %s could not build or install. The fresh install passed.\n%s\n' \
    "$package" "$published_version" "$reason"
  exit 0
fi
installed="$(docker exec "$container" pacman -Q -- "$package")"
# systemd mounts its own /tmp after boot, so copy to the container's home.
upgrade_file="/home/builder/${candidate_file##*/}"
docker cp "$candidate_file" "$container:$upgrade_file"
install_candidate "$upgrade_file"
check_install
echo "Installed candidate $package $candidate_version over published $installed."
