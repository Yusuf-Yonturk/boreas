#!/bin/bash
# Build the Boreas pacman packages from a git ref and put them into a pacman repository tree.
#
#   packaging/repo/publish.sh --repo-dir ~/boreas-repo --key <GPG key id>
#   packaging/repo/publish.sh --repo-dir /tmp/try --no-sign        # local trial, unsigned
#
# The PKGBUILDs are read from the ref (default origin/main), not from the working tree, so a
# checkout of another branch or uncommitted changes never reach a package. Nothing is pushed:
# the script fills <repo-dir>/x86_64 and prints what to commit.
set -euo pipefail

REPO_NAME=boreas
REF=origin/main
REPO_DIR=
KEY=${BOREAS_REPO_KEY:-}
SIGN=1
PACKAGES=(boreas boreas-smu-dkms)

usage() {
    sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'
    echo
    echo "Options: --repo-dir DIR  --key KEYID  --ref GITREF  --no-sign  --only PKG"
    exit "${1:-0}"
}

while [ $# -gt 0 ]; do
    case "$1" in
        --repo-dir) REPO_DIR=$2; shift 2 ;;
        --key) KEY=$2; shift 2 ;;
        --ref) REF=$2; shift 2 ;;
        --no-sign) SIGN=0; shift ;;
        --only) PACKAGES=("$2"); shift 2 ;;
        -h|--help) usage 0 ;;
        *) echo "unknown option: $1" >&2; usage 2 ;;
    esac
done

[ -n "$REPO_DIR" ] || { echo "--repo-dir is required" >&2; exit 2; }
if [ "$SIGN" = 1 ] && [ -z "$KEY" ]; then
    echo "--key (or BOREAS_REPO_KEY) is required; use --no-sign only for a local trial" >&2
    exit 2
fi
if [ "$SIGN" = 1 ] && ! gpg --list-secret-keys "$KEY" >/dev/null 2>&1; then
    echo "no secret key for '$KEY' in this keyring" >&2
    exit 2
fi

SRC_ROOT=$(git -C "$(dirname "$0")" rev-parse --show-toplevel)
git -C "$SRC_ROOT" rev-parse --verify --quiet "$REF^{commit}" >/dev/null \
    || { echo "git ref not found: $REF" >&2; exit 2; }

# makepkg writes PACKAGER into every package; without it pacman -Qi shows "Unknown Packager".
# PACKAGER from the environment or a makepkg.conf wins; otherwise the git identity of this checkout.
if [ -z "${PACKAGER:-}" ] && ! grep -qs '^PACKAGER=' /etc/makepkg.conf /etc/makepkg.conf.d/*.conf \
        "$HOME/.makepkg.conf" "${XDG_CONFIG_HOME:-$HOME/.config}/pacman/makepkg.conf"; then
    git_name=$(git -C "$SRC_ROOT" config user.name || true)
    git_email=$(git -C "$SRC_ROOT" config user.email || true)
    if [ -n "$git_name" ] && [ -n "$git_email" ]; then
        export PACKAGER="$git_name <$git_email>"
    fi
fi
echo "==> packager: ${PACKAGER:-makepkg.conf (or Unknown Packager)}"

mkdir -p "$REPO_DIR/x86_64"
REPO_DIR=$(cd "$REPO_DIR" && pwd)
OUT=$REPO_DIR/x86_64
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

built=()
for pkg in "${PACKAGES[@]}"; do
    echo "==> $pkg from $REF"
    mkdir -p "$WORK/$pkg"
    git -C "$SRC_ROOT" archive "$REF" "packaging/aur/$pkg" \
        | tar -x -C "$WORK/$pkg" --strip-components=3
    # The PKGBUILDs name their owner "aur" (shown when install.sh or the in-app update meets a
    # packaged copy). A copy from this repository is named after it instead.
    if grep -q 'BOREAS_PACKAGED=aur' "$WORK/$pkg/PKGBUILD"; then
        sed -i 's/BOREAS_PACKAGED=aur[a-z-]*/BOREAS_PACKAGED=pacman/' "$WORK/$pkg/PKGBUILD"
    fi
    (
        cd "$WORK/$pkg"
        # --nodeps: boreas-smu-dkms depends on the boreas package, which the build machine
        # need not have installed through pacman. A missing build tool still fails check().
        if [ "$SIGN" = 1 ]; then
            PKGDEST=$WORK/out makepkg -f --nodeps --sign --key "$KEY"
        else
            PKGDEST=$WORK/out makepkg -f --nodeps
        fi
    )
done

shopt -s nullglob
for f in "$WORK"/out/*.pkg.tar.zst; do
    name=$(basename "$f")
    pkgname=$(bsdtar -xOf "$f" .PKGINFO | sed -n 's/^pkgname = //p')
    # one version of each package in the tree: drop the files of the older ones
    for old in "$OUT/$pkgname"-[0-9]*.pkg.tar.zst; do
        [ "$(bsdtar -xOf "$old" .PKGINFO | sed -n 's/^pkgname = //p')" = "$pkgname" ] || continue
        [ "$(basename "$old")" = "$name" ] || rm -f "$old" "$old.sig"
    done
    cp -f "$f" "$OUT/"
    if [ "$SIGN" = 1 ]; then cp -f "$f.sig" "$OUT/"; else rm -f "$OUT/$name.sig"; fi
    built+=("$OUT/$name")
done
[ ${#built[@]} -gt 0 ] || { echo "no package was built" >&2; exit 1; }

# repo-add keeps the previous database as *.old; a stale one from a signed run must not stay
rm -f "$OUT/$REPO_NAME".{db,files}{,.sig} "$OUT/$REPO_NAME".{db,files}.tar.gz.old{,.sig}
if [ "$SIGN" = 1 ]; then
    repo-add --sign --key "$KEY" --remove "$OUT/$REPO_NAME.db.tar.gz" "${built[@]}"
else
    rm -f "$OUT/$REPO_NAME".{db,files}.tar.gz.sig
    repo-add --remove "$OUT/$REPO_NAME.db.tar.gz" "${built[@]}"
fi

# repo-add leaves boreas.db and boreas.files as symlinks; a static host serves real files only
for kind in db files; do
    rm -f "$OUT/$REPO_NAME.$kind" "$OUT/$REPO_NAME.$kind.sig"
    cp "$OUT/$REPO_NAME.$kind.tar.gz" "$OUT/$REPO_NAME.$kind"
    if [ -f "$OUT/$REPO_NAME.$kind.tar.gz.sig" ]; then
        cp "$OUT/$REPO_NAME.$kind.tar.gz.sig" "$OUT/$REPO_NAME.$kind.sig"
    fi
done
rm -f "$OUT/$REPO_NAME".{db,files}.tar.gz.old{,.sig}

: > "$REPO_DIR/.nojekyll"
if [ "$SIGN" = 1 ]; then
    gpg --armor --export "$KEY" > "$REPO_DIR/boreas.asc"
fi

echo
echo "Repository tree: $OUT"
ls -1 "$OUT"
echo
echo "Not pushed. To publish: commit and push $REPO_DIR"
