#!/usr/bin/env bash
# Publishes latest.json (the update feed installed servers poll) and the apt/dnf repositories
# to the gh-pages branch. Usage: publish.sh <version> <dir-with-release-files>
set -euo pipefail
version="$1"; files="$(cd "$2" && pwd)"
repo="${GITHUB_REPOSITORY:-Sepiidae/echobook-server}"
base="https://github.com/$repo/releases/download/v$version"

work=$(mktemp -d)
git clone --depth 1 --branch gh-pages "https://x-access-token:${GH_TOKEN}@github.com/$repo" "$work" 2>/dev/null \
  || { git init -q -b gh-pages "$work"; git -C "$work" remote add origin "https://x-access-token:${GH_TOKEN}@github.com/$repo"; }

python3 - "$version" "$base" "$files" > "$work/latest.json" <<'PY'
import hashlib, json, pathlib, sys
version, base, files = sys.argv[1], sys.argv[2], pathlib.Path(sys.argv[3])
assets = {}
for f in sorted(files.iterdir()):
    if f.name == "SHA256SUMS":
        continue
    assets[f.name] = {"url": f"{base}/{f.name}", "sha256": hashlib.sha256(f.read_bytes()).hexdigest()}
print(json.dumps({"version": version, "assets": assets}, indent=2))
PY

# apt (flat repository) and dnf repository
sudo apt-get install -y -qq dpkg-dev createrepo-c >/dev/null
mkdir -p "$work/apt" "$work/rpm"
cp "$files"/*.deb "$work/apt/" && (cd "$work/apt" && dpkg-scanpackages --multiversion . > Packages && gzip -kf Packages)
cp "$files"/*.rpm "$work/rpm/" && createrepo_c -q "$work/rpm"
cat > "$work/rpm/echobook-server.repo" <<REPO
[echobook-server]
name=EchoBook Server
baseurl=https://${repo%%/*}.github.io/${repo#*/}/rpm
enabled=1
gpgcheck=0
REPO

cd "$work"
git add -A
git -c user.name="github-actions" -c user.email="github-actions@users.noreply.github.com" commit -qm "Release v$version"
git push -q origin gh-pages
