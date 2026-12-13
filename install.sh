#!/bin/sh
# Install: sudo ./install.sh      For packaging: DESTDIR=... ./install.sh --files-only
# Use --prefix DIR to choose an installation prefix. Updates reuse the existing prefix.
# A fresh install on a read-only system defaults to /usr/local.
# A package also sets BOREAS_PACKAGED=<name> to switch the in-app update off:
# the package manager updates Boreas.
set -e
# sudo can keep a private user umask (077): every file installed here must stay world-readable
umask 022
D="${DESTDIR:-}"
SRC="$(cd "$(dirname "$0")" && pwd)"

normalise_prefix() (
    LC_ALL=C
    case "$1" in /*) ;; *) return 1 ;; esac
    case "$1/" in *[!A-Za-z0-9._/-]*|*/../*) return 1 ;; esac
    # Resolve empty and dot components so aliases of /usr use the default layout.
    rest=$1
    prefix=""
    while [ -n "$rest" ]; do
        rest=${rest#/}
        component=${rest%%/*}
        rest=${rest#"$component"}
        case "$component" in ''|.) ;; *) prefix=$prefix/$component ;; esac
    done
    [ -n "$prefix" ] || return 1
    printf '%s\n' "$prefix"
)

usage() {
    echo "Usage: $0 [--files-only] [--prefix DIR | --prefix=DIR]" >&2
    exit 2
}

requested=""
files_only=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --files-only) files_only=1; shift; continue ;;
        --prefix) [ "$#" -ge 2 ] || usage; arg=$2; shift ;;
        --prefix=*) arg=${1#*=} ;;
        *) usage ;;
    esac
    requested=$(normalise_prefix "$arg") || usage
    shift
done
if [ -n "$files_only" ]; then
    set -- --files-only
else
    set --
fi

# Fail before modifying files when root is required.
if [ -z "$D" ] && [ "$(id -u)" != 0 ]; then
    echo "Run as root: sudo ./install.sh" >&2
    exit 1
fi
# A copy a package owns is updated by the package manager only: installing over it from here
# would take files the package owns and clear the mark that keeps the in-app update off.
# Only a package build (--files-only into DESTDIR) may replace it.
# DESTDIR=/ is this machine too, so only the slashes are left out of the check.
# (A function since --prefix: the place is chosen first. Its lines are kept as they were, unindented.)
check_usr_packaged() {
if [ -f "$D/usr/lib/boreas/packaged" ] && { [ "$1" != "--files-only" ] || [ -z "$(printf %s "$D" | tr -d /)" ]; }; then
    echo "Boreas is installed as a package ($(cat "$D/usr/lib/boreas/packaged")). Update it with your" \
        "package manager, or remove the package before installing from source." >&2
    exit 1
fi
}
# DESTDIR stages files for a package. Without --files-only the steps after the copy (language
# file, masking, service restart) would run against this machine while the files went elsewhere.
if [ -n "$D" ] && [ "$1" != "--files-only" ]; then
    check_usr_packaged "$@"
    echo "DESTDIR is for packaging and needs --files-only: DESTDIR=... ./install.sh --files-only" >&2
    exit 1
fi

# Where Boreas goes. /usr unless: --prefix names a place, a copy is already installed elsewhere (it
# is updated where it is; /etc/boreas/prefix records a place other than /usr), or this is a
# read-only system such as Fedora Atomic, found by what it is: /run/ostree-booted exists or /usr
# cannot be written. A package build (DESTDIR) never looks at the build machine for that.
RECORD=/etc/boreas/prefix
readonly_system=""
if [ -z "$D" ] && { [ -e "${BOREAS_OSTREE_MARK:-/run/ostree-booted}" ] || { [ -d /usr/ ] && ! [ -w /usr/ ]; }; }; then
    readonly_system=1
fi

existing=""
recorded=""
if [ -f "$D$RECORD" ] && value=$(cat "$D$RECORD") &&
    recorded=$(normalise_prefix "$value") && [ -d "$D$recorded/lib/boreas/boreas" ]; then
    existing=$recorded
fi
if [ -d "$D/usr/lib/boreas/boreas" ]; then
    if [ -n "$existing" ] && [ "$existing" != /usr ]; then
        echo "Boreas is installed under both /usr and $existing. Remove one copy with uninstall.sh before installing." >&2
        exit 1
    fi
    existing=/usr
elif [ -z "$existing" ] && [ -d "$D/usr/local/lib/boreas/boreas" ]; then
    local_prefix=/usr/local/
    existing=${local_prefix%/}
fi

prefix_reason=""
if [ -n "$requested" ]; then
    if [ -n "$existing" ] && [ "$requested" != "$existing" ]; then
        echo "Boreas is already installed under $existing. Remove it first with sudo ./uninstall.sh," \
            "or run the installer without --prefix to update it where it is." >&2
        exit 1
    fi
    PREFIX=$requested
elif [ -n "$existing" ]; then
    PREFIX=$existing
    if [ "$existing" = "$recorded" ]; then
        prefix_reason="the recorded installation prefix"
    fi
elif [ -n "$readonly_system" ]; then
# (at the line start: the tests point this line at their own folder)
PREFIX=/usr/local
    prefix_reason="the system is read-only"
else
    PREFIX=/usr
fi
check_usr_packaged "$@"
# Root runs the programs under the prefix at every start and after every sleep, so a prefix that
# anyone but root can change hands root to them. The same rule as the in-app update: the prefix,
# the folders Boreas uses in it and every folder above them belong to root, and only root can
# write to them. A package build (DESTDIR) is not this machine and is not checked.
if [ -z "$D" ] && [ "$PREFIX" != /usr ]; then
    for folder in "$PREFIX/bin" "$PREFIX/lib/boreas"; do
        path=$(realpath -m "$folder")
        while :; do
            if [ -e "$path" ]; then
                owner_mode=$(stat -L -c '%u %a' "$path")
                case "${owner_mode%% *}:${owner_mode#* }" in
                    0:*[2367]|0:*[2367]?|[!0]*)
                        echo "$path can be changed by a user other than root, so Boreas is not installed under $PREFIX:" \
                            "the service would run programs from there as root." \
                            "Choose a prefix only root can write to, such as /usr/local or /opt/boreas." >&2
                        exit 1 ;;
                esac
            fi
            case "$path" in /) break ;; esac
            path=$(dirname "$path")
        done
    done
fi
if [ -n "$readonly_system" ] && [ "$PREFIX" = /usr ]; then
    echo "/usr is read-only on this system; use a writable prefix after removing any existing /usr copy with uninstall.sh." >&2
    exit 1
fi

# The default install under /usr: these lines are kept exactly as they were before --prefix existed
# (unindented on purpose), so nothing moves for an existing install or a package build.
if [ "$PREFIX" = /usr ]; then
# The version being replaced, read before its files go (empty on a fresh install): boreas-setup
# takes over the masks of a version that kept no record of them, before anything is replaced,
# so a run stopped halfway and started again does not lose them.
previous=$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' "$D/usr/lib/boreas/boreas/__init__.py" 2>/dev/null || true)
# Also for --files-only on this machine (tools/install-reviewed.sh): the old copy's files are replaced here too.
if [ -z "$D" ]; then
    sh "$SRC/data/boreas-setup" adopt --previous="$previous"
fi
# clear the code folder so modules left over from an older version do not linger
rm -rf "$D/usr/lib/boreas/boreas"
install -d "$D/usr/lib/boreas/boreas/gui"
install -m644 "$SRC"/boreas/*.py "$D/usr/lib/boreas/boreas/"
install -m644 "$SRC"/boreas/gui/*.py "$D/usr/lib/boreas/boreas/gui/"
install -d "$D/usr/lib/boreas/boreas/locales"
install -m644 "$SRC"/boreas/locales/*.py "$D/usr/lib/boreas/boreas/locales/"
install -Dm755 "$SRC/data/bin/boreas" "$D/usr/bin/boreas"
install -Dm755 "$SRC/data/bin/boreasd" "$D/usr/bin/boreasd"
install -Dm755 "$SRC/data/bin/boreasctl" "$D/usr/bin/boreasctl"
install -Dm755 "$SRC/data/boreas-setup" "$D/usr/bin/boreas-setup"
# the root side of the in-app update (pkexec starts it); root's file, next to root's code
install -m755 "$SRC/data/boreas-update" "$D/usr/lib/boreas/boreas-update"
# Present only in a copy a package owns; a copy installed by this script updates itself.
rm -f "$D/usr/lib/boreas/packaged"
if [ "$1" = "--files-only" ] && [ -n "${BOREAS_PACKAGED:-}" ]; then
    printf '%s\n' "$BOREAS_PACKAGED" > "$D/usr/lib/boreas/packaged"
fi
install -Dm644 "$SRC/data/boreasd.service" "$D/usr/lib/systemd/system/boreasd.service"
install -Dm755 "$SRC/data/boreas.sleep" "$D/usr/lib/systemd/system-sleep/boreas"
install -Dm644 "$SRC/data/boreas.desktop" "$D/usr/share/applications/boreas.desktop"
install -Dm644 "$SRC/data/boreas.svg" "$D/usr/share/icons/hicolor/scalable/apps/boreas.svg"
# simple icon for small sizes (title bar, tray): the curves are unreadable at 16-24 px
for s in 16 22 24; do
    install -Dm644 "$SRC/data/boreas-small.svg" "$D/usr/share/icons/hicolor/${s}x${s}/apps/boreas.svg"
done

install -Dm644 "$SRC/THIRD_PARTY_NOTICES.md" "$D/usr/share/doc/boreas/THIRD_PARTY_NOTICES.md"

# Files left by the retired built-in GPU helper go on a live install, also the reviewed one
# (tools/install-reviewed.sh runs --files-only without DESTDIR, and DESTDIR=/ is this machine too);
# never in a package stage.
if [ -z "$(printf %s "$D" | tr -d /)" ]; then
    rm -f /usr/lib/boreas/boreas-gpu-engine /usr/lib/boreas/boreas-gpu-engine.sha256 \
          /usr/share/doc/boreas/LICENSE.cardwire
    if [ -e /etc/boreas/boreas-gpu-engine ] || [ -L /etc/boreas/boreas-gpu-engine ]; then
        echo "/etc/boreas/boreas-gpu-engine is no longer used; the file was kept."
    fi
    # Copies of a changed helper that an older installer kept aside for the admin
    if [ -d /etc/boreas/preserved-gpu-engines ]; then
        echo "/etc/boreas/preserved-gpu-engines is no longer used; the folder was kept."
    fi
fi
else
    # Another prefix: a default install is staged in a private folder, the paths inside the staged
    # files are rewritten to the prefix, and the result is copied into place. The unit files go to
    # /etc/systemd/system. systemd-sleep(8) reads hooks only from /usr/lib/systemd/system-sleep, so
    # boreas-resume.service takes the place of the sleep hook.
    if [ -f "$D$PREFIX/lib/boreas/packaged" ] && { [ "$1" != "--files-only" ] || [ -z "$(printf %s "$D" | tr -d /)" ]; }; then
        echo "Boreas is installed as a package ($(cat "$D$PREFIX/lib/boreas/packaged")). Update it with your" \
            "package manager, or remove the package before installing from source." >&2
        exit 1
    fi
    if [ -n "$prefix_reason" ]; then
        echo "Installing Boreas under $PREFIX ($prefix_reason)."
    fi
    previous=$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' "$D$PREFIX/lib/boreas/boreas/__init__.py" 2>/dev/null || true)
    if [ -z "$D" ]; then
        BOREAS_INSTALLED_SETUP="${BOREAS_INSTALLED_SETUP:-$PREFIX/bin/boreas-setup}" \
            sh "$SRC/data/boreas-setup" adopt --previous="$previous"
    fi
    (
        # On this machine the staging folder is in /tmp, not in TMPDIR: a TMPDIR that came in from
        # a user's environment is a folder that user can swap under root. A package build keeps TMPDIR.
        if [ -z "$D" ]; then
            stage=$(mktemp -d /tmp/boreas-install.XXXXXX)
        else
            stage=$(mktemp -d)
        fi
        trap 'rm -rf "$stage"' 0
        trap 'exit 1' HUP INT TERM
        if [ "$1" = "--files-only" ]; then
            export BOREAS_PACKAGED="${BOREAS_PACKAGED:-}"
        else
            unset BOREAS_PACKAGED
        fi
        DESTDIR="$stage" sh "$0" --files-only

        install -m644 "$SRC/data/boreas-resume.service" "$stage/boreas-resume.service"
        # Through two marks: a prefix may itself hold one of these paths (/opt/usr/lib/boreas), and
        # a path written by the first replacement must not be taken by the second.
        find "$stage" -type f -exec sed -i \
            -e 's|/usr[/]bin/boreas|@BOREAS_BIN@|g' \
            -e 's|/usr[/]lib/boreas|@BOREAS_LIB@|g' \
            -e "s|@BOREAS_BIN@|$PREFIX/bin/boreas|g" \
            -e "s|@BOREAS_LIB@|$PREFIX/lib/boreas|g" {} +

        stage_usr="$stage/usr"
        dest="$D$PREFIX"
        install -d "$dest/bin" "$dest/lib/boreas"
        install -m755 "$stage_usr"/bin/boreas* "$dest/bin/"
        rm -rf "$dest/lib/boreas/boreas"
        rm -f "$dest/lib/boreas/packaged"
        cp -Rp "$stage_usr/lib/boreas/boreas" "$dest/lib/boreas/"
        install -m755 "$stage_usr/lib/boreas/boreas-update" "$dest/lib/boreas/"
        if [ -f "$stage_usr/lib/boreas/packaged" ]; then
            install -m644 "$stage_usr/lib/boreas/packaged" "$dest/lib/boreas/"
        fi
        for path in applications/boreas.desktop doc/boreas/THIRD_PARTY_NOTICES.md \
            icons/hicolor/scalable/apps/boreas.svg icons/hicolor/16x16/apps/boreas.svg \
            icons/hicolor/22x22/apps/boreas.svg icons/hicolor/24x24/apps/boreas.svg; do
            install -Dm644 "$stage_usr/share/$path" "$dest/share/$path"
        done

        UNITDIR=/etc/systemd/system
        install -Dm644 "$stage_usr/lib/systemd/system/boreasd.service" "$D$UNITDIR/boreasd.service"
        install -Dm644 "$stage/boreas-resume.service" "$D$UNITDIR/boreas-resume.service"
        printf '%s\n' "$PREFIX" > "$stage/prefix"
        install -Dm644 "$stage/prefix" "$D$RECORD"
    )
fi

[ "$1" = "--files-only" ] && exit 0

if [ "$(id -u)" != 0 ]; then
    echo "Run as root: sudo ./install.sh" >&2
    exit 1
fi

# UI language: asked (Enter = English or the previous choice). Without asking: sudo BOREAS_LANG=tr ./install.sh
CONF=/etc/xdg/boreas/boreas.conf
# The languages come from boreas/i18n.py (also the ones in boreas/locales/), so the menu never falls behind.
# -I with the source folder named explicitly; dont_write_bytecode: no root-owned __pycache__ in the source folder.
boreas_lang() {
    python3 -I -c 'import sys; sys.dont_write_bytecode = True; sys.path.insert(0, sys.argv[1]); from boreas import i18n; i18n.install_cli(sys.argv[2])' \
        "$SRC" "$1"
}
CODES=$(boreas_lang codes 2>/dev/null) || CODES=""
if [ -z "$CODES" ]; then
    echo "Warning: could not read the language list from $SRC/boreas; using English"
    CODES=en
fi
# $1: a number from the menu or a language code in any case (de, zh_TW, zh-tw); prints the code or nothing
pick_lang() {
    # LC_ALL=C: under a Turkish locale tr(1) would not lower-case I
    want=$(printf %s "$1" | LC_ALL=C tr 'A-Z-' 'a-z_')
    n=0
    for c in $CODES; do
        n=$((n + 1))
        if [ "$want" = "$n" ] || [ "$want" = "$(printf %s "$c" | LC_ALL=C tr 'A-Z' 'a-z')" ]; then
            printf '%s\n' "$c"
            return 0
        fi
    done
}
cur=$(sed -n 's/^language=//p' "$CONF" 2>/dev/null || true)
lang="${BOREAS_LANG:-}"
if [ -z "$lang" ] && [ -t 0 ]; then
    echo "Interface language:"
    # in columns as wide as the terminal allows; every line starts with a left-to-right mark (U+200E)
    # so the terminal does not reverse a line that holds Arabic
    boreas_lang menu 2>/dev/null || true
    printf "Choose 1-%s or type a code [%s]: " "$(echo $CODES | wc -w)" "${cur:-en}"
    read -r ans || ans=""
    lang=$(pick_lang "$ans")
    # a choice that is not in the list keeps the previous language, like Enter
    [ -z "$ans" ] || [ -n "$lang" ] || echo "Unknown choice '$ans'"
fi
lang="${lang:-${cur:-en}}"
picked=$(pick_lang "$lang")
if [ -z "$picked" ]; then
    echo "Unknown language '$lang', using English"
    picked=en
fi
lang="$picked"
install -d /etc/xdg/boreas
printf '[General]\nlanguage=%s\n' "$lang" > "$CONF"
# every user's GUI reads the language: a file kept from an older run under umask 077 is opened up too
chmod 644 "$CONF"
echo "Language: $lang (each user can change it from the globe button in the window)"

# The install command for a missing package: $1 is its name on Arch/CachyOS, $2 on Fedora
pkg_hint() {
    if [ -n "$readonly_system" ] && command -v rpm-ostree >/dev/null 2>&1; then
        echo "Fedora Atomic: rpm-ostree install $2, then reboot"
        return
    fi
    if command -v dnf >/dev/null 2>&1; then
        echo "Fedora: sudo dnf install $2"
    else
        echo "Arch/CachyOS: sudo pacman -S $1"
    fi
}

# UI dependencies (the service only needs python3)
if ! python3 -I -c "import PySide6" 2>/dev/null; then
    echo "Warning: the UI needs PySide6 ($(pkg_hint pyside6 python3-pyside6))"
elif ! python3 -I -c "import PySide6.QtSvg" 2>/dev/null; then
    echo "Warning: the UI needs QtSvg ($(pkg_hint qt6-svg qt6-qtsvg))"
fi
[ -d /usr/lib/qt6/plugins/platforms ] && ! ls /usr/lib/qt6/plugins/platforms/*wayland* >/dev/null 2>&1 &&
    echo "Warning: qt6-wayland is recommended for a sharp UI on Wayland ($(pkg_hint qt6-wayland qt6-qtwayland))"
# fl: the fontconfig language tag that needs a font beyond the usual Latin/Cyrillic/Greek set
case "$lang" in
    zh|ja|ko) fl="$lang"; pkg=noto-fonts-cjk; fedora_pkg=google-noto-sans-cjk-fonts ;;
    zh_TW) fl=zh-tw; pkg=noto-fonts-cjk; fedora_pkg=google-noto-sans-cjk-fonts ;;
    hi|ne) fl="$lang"; pkg=noto-fonts; fedora_pkg=google-noto-sans-devanagari-fonts ;;
    ar) fl="$lang"; pkg=noto-fonts; fedora_pkg=google-noto-sans-arabic-fonts ;;
    th) fl="$lang"; pkg=noto-fonts; fedora_pkg=google-noto-sans-thai-fonts ;;
    bn) fl="$lang"; pkg=noto-fonts; fedora_pkg=google-noto-sans-bengali-fonts ;;
    *) fl="" ;;
esac
if [ -n "$fl" ] && command -v fc-list >/dev/null && [ -z "$(fc-list :lang="$fl" 2>/dev/null | head -n1)" ]; then
    echo "Warning: no font found for '$lang' ($(pkg_hint "$pkg" "$fedora_pkg"))"
fi

# Optional: the CPU's own temperature ceiling through the boreas_smu kernel module (smu/, DKMS).
# BOREAS_SMU=1 switches it on, BOREAS_SMU=0 off; /etc/boreas/smu and smu-off keep the choice across
# installs and the in-app update (which has no environment). Without a choice, every CPU family the
# module knows defaults on. A failed build or unsupported CPU is only a warning: power-feedback stays.
SMU_PKG=boreas-smu
SMU_VER=1
# modinfo defaults to the running kernel. Its DKMS path or an installed DKMS entry
# for this kernel establishes ownership; without dkms, the source directory does too.
smu_foreign=""
smu_module=$(modinfo -n boreas_smu </dev/null 2>/dev/null || true)
case "$smu_module" in
    /*/updates/dkms/*) ;; # DKMS's file remains ours even after dkms itself was removed
    /*)
        smu_foreign="$smu_module"
        if command -v dkms >/dev/null 2>&1; then
            smu_kernel=$(uname -r)
            smu_dkms_status=$(dkms status -m "$SMU_PKG" -v "$SMU_VER" -k "$smu_kernel" </dev/null 2>/dev/null || true)
            while IFS= read -r smu_entry; do
                case "$smu_entry" in
                    "$SMU_PKG/$SMU_VER, $smu_kernel, "*": installed"*) smu_foreign="" ;;
                esac
            done <<EOF
$smu_dkms_status
EOF
        elif [ -d "/usr/src/$SMU_PKG-$SMU_VER" ]; then
            smu_foreign=""
        fi
        ;;
esac
smu_off() {
    rm -f /etc/modules-load.d/boreas-smu.conf
    modprobe -r boreas_smu 2>/dev/null || true
    if command -v dkms >/dev/null 2>&1; then
        dkms remove "$SMU_PKG/$SMU_VER" --all </dev/null >/dev/null 2>&1 || true
    fi
    if [ -z "$smu_foreign" ]; then
        rm -rf "/usr/src/$SMU_PKG-$SMU_VER"
    fi
}
# The running service gives the CPU its default ceiling back when it stops; it must do that while the
# module and the opt-in are still here (boreas-setup enable starts it again below; a switched-off
# Boreas the user started by hand is started again through --was-running).
was_running=""
if systemctl is-active --quiet boreasd.service 2>/dev/null; then
    was_running="--was-running"
fi
systemctl stop boreasd.service 2>/dev/null || true
if [ -n "$readonly_system" ] && [ -z "$smu_foreign" ]; then
    echo "CPU temperature ceiling: boreas_smu is not built on a read-only system (DKMS does not fit an image-based system); the software temperature target is used. packaging/fedora has an akmod spec for the module."
else
# from $SRC: python -m puts the current directory first on sys.path, so a boreas/ folder where the
# installer was started cannot stand in for these sources. A failure keeps the saved choice and the
# install goes on, so boreasd is started again below.
(cd "$SRC" && python3 -m boreas.ryzen install-choice) ||
    echo "Warning: the CPU temperature ceiling choice could not be saved; keeping the one in /etc/boreas"
if [ -f /etc/boreas/smu ]; then
    smu_secure_boot=""
    if command -v mokutil >/dev/null 2>&1; then
        case "$(mokutil --sb-state </dev/null 2>/dev/null || true)" in
            *"SecureBoot enabled"*)
                smu_secure_boot=1
                ;;
        esac
    else
        smu_secure_boot_efivar=/sys/firmware/efi/efivars/SecureBoot-8be4df61-93ca-11d2-aa0d-00e098032b8c
        smu_secure_boot_byte=$(od -An -t u1 "$smu_secure_boot_efivar" 2>/dev/null |
            awk 'NF {byte=$NF} END {print byte}')
        [ "$smu_secure_boot_byte" != 1 ] || smu_secure_boot=1
    fi
    if [ -n "$smu_secure_boot" ]; then
        echo "Secure Boot is on: boreas_smu loads only if it is signed with a key enrolled in MOK. See docs/cpu-smu.md#secure-boot."
    fi
    smu_built=""
    if [ -z "$smu_foreign" ]; then
        smu_off  # a rebuild from these sources, also after an update of the module
    fi
    if [ -n "$smu_foreign" ]; then
        : # use the other package's module without unloading or rebuilding it
    elif ! command -v dkms >/dev/null 2>&1; then
        echo "Warning: the CPU temperature ceiling needs dkms and the kernel headers" \
            "($(pkg_hint "dkms linux-headers" "dkms kernel-devel")); using power-feedback; BOREAS_SMU=0 switches it off"
    else
        install -d "/usr/src/$SMU_PKG-$SMU_VER"
        install -m644 "$SRC/smu/boreas_smu.c" "$SRC/smu/Makefile" "$SRC/smu/dkms.conf" "/usr/src/$SMU_PKG-$SMU_VER/"
        if smu_log=$(mktemp /tmp/boreas-smu.XXXXXX 2>/dev/null); then
            trap 'rm -f "$smu_log"' 0
        else
            smu_log=/dev/null
        fi
        smu_added=""
        if dkms add "$SMU_PKG/$SMU_VER" </dev/null >"$smu_log" 2>&1; then
            smu_added=1
            # every installed kernel with headers, not only the running one
            for k in /usr/lib/modules/*; do
                [ -d "$k/build" ] || continue
                kv=${k##*/}
                echo "Building boreas_smu for kernel $kv (this can take a few minutes)"
                if dkms install "$SMU_PKG/$SMU_VER" -k "$kv" </dev/null >"$smu_log" 2>&1; then
                    smu_built="$smu_built $kv"
                else
                    echo "Warning: the CPU temperature ceiling module did not build for kernel $kv" \
                        "(see /var/lib/dkms/$SMU_PKG/$SMU_VER/build/make.log)"
                    if [ "$smu_log" != /dev/null ]; then
                        tail -n 15 "$smu_log" | sed 's/^/    /'
                    fi
                fi
            done
        fi
        if [ -z "$smu_built" ]; then
            echo "Warning: the CPU temperature ceiling module could not be built; using power-feedback"
            if [ -z "$smu_added" ] && [ "$smu_log" != /dev/null ]; then
                tail -n 15 "$smu_log" | sed 's/^/    /'
            fi
        fi
        if [ "$smu_log" != /dev/null ]; then
            rm -f "$smu_log"
        fi
        trap - 0
    fi
    if [ -n "$smu_foreign" ] || [ -n "$smu_built" ]; then
        printf 'boreas_smu\n' > /etc/modules-load.d/boreas-smu.conf
        if smu_modprobe_error=$(modprobe boreas_smu 2>&1 >/dev/null); then
            if [ -n "$smu_foreign" ]; then
                echo "CPU temperature ceiling: using boreas_smu installed by another package ($smu_foreign)"
            else
                echo "CPU temperature ceiling: on (kernel module boreas_smu)"
            fi
        else
            # Only a key rejection warrants keeping the boot entry for enrollment and reboot.
            smu_key_rejected=""
            if [ -n "$smu_secure_boot" ]; then
                case "$(printf '%s' "$smu_modprobe_error" | LC_ALL=C tr '[:upper:]' '[:lower:]')" in
                    *"key was rejected"*|*"required key not available"*) smu_key_rejected=1 ;;
                esac
            fi
            if [ -n "$smu_key_rejected" ]; then
                echo "Warning: boreas_smu did not load; using power-feedback. Secure Boot may be rejecting the module until its key is enrolled." \
                    "After enrolling it (mokutil) and rebooting, it loads by itself."
            else
                if [ -n "$smu_foreign" ]; then
                    rm -f /etc/modules-load.d/boreas-smu.conf
                else
                    case " $smu_built " in
                        *" $(uname -r) "*) rm -f /etc/modules-load.d/boreas-smu.conf ;;
                    esac
                fi
                echo "Warning: boreas_smu did not load (unsupported CPU or BIOS, see: journalctl -k -g boreas_smu);" \
                    "using power-feedback"
            fi
        fi
    fi
else
    smu_off
fi
fi

# hand the hardware to Boreas: masks asusd / supergfxd / power-profiles-daemon (undo: uninstall.sh)
# and starts boreasd, unless the user switched Boreas off with boreas-setup disable
if [ "$PREFIX" = /usr ]; then
/usr/bin/boreas-setup enable --keep-off $was_running
else
    systemctl enable boreas-resume.service ||
        echo "Warning: could not enable boreas-resume.service" >&2
    "$PREFIX/bin/boreas-setup" enable --keep-off $was_running
fi
echo "Installed. UI: boreas   CLI: boreasctl status"
