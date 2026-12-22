#!/bin/sh
# Rebuild Alpine's package only where upstream enables its x86-64 seccomp filter.
set -eu
mkdir -p /out
[ "$(apk --print-arch)" = x86_64 ] || exit 0
revision=1d539b51c094bb2ea3ddaaa6a4b49d7ab64d22a0
base=https://raw.githubusercontent.com/alpinelinux/aports/$revision/community/vsftpd
fetch() { curl --fail --silent --show-error --location --retry 4 --proto '=https' "$1" -o "$2"; }
fetch "$base/APKBUILD" APKBUILD
echo 'e29686666288728dab6fd6466d16699ed9b2cf708d7d42725bc26c1f03c1b267  APKBUILD' | sha256sum -c -
. ./APKBUILD
test "$pkgver-r$pkgrel" = "$VSFTPD_VERSION"
printf '%s\n' "$sha512sums" | sed '/^$/d' > checksums
test "$(wc -l < checksums)" -eq 10
fetch "https://security.appspot.com/downloads/vsftpd-$pkgver.tar.gz" "vsftpd-$pkgver.tar.gz"
awk '!/\.tar\.gz$/ {print $2}' checksums | xargs -P 5 -n1 sh -ec '
    curl --fail --silent --show-error --location --retry 4 --proto "=https" "$0/$1" -o "$1"
' "$base"
sha512sum -c checksums
# Supply the corresponding source, Alpine recipe, patches and rebuild script.
sources=/out/usr/share/sftpwarden/vsftpd-source
mkdir -p "$sources"
cp APKBUILD checksums vsftpd-*tar.gz vsftpd.initd vsftpd.confd *.patch /build-vsftpd.sh /vsftpd-musl.patch "$sources/"
tar -xzf "vsftpd-$pkgver.tar.gz"
cd "vsftpd-$pkgver"
for file in $source; do
    case "$file" in
        *.patch) patch --batch --forward -p1 < "../$file" ;;
    esac
done
patch --batch --forward --fuzz=0 -p1 < /vsftpd-musl.patch > /tmp/ftp-patch-log || { cat /tmp/ftp-patch-log; exit 1; }
if grep -E 'offset|fuzz' /tmp/ftp-patch-log; then exit 1; fi
CARCH=x86_64
CFLAGS="-Os -fstack-protector-strong -fstack-clash-protection -D_FORTIFY_SOURCE=2 -fPIE"
export MAKEFLAGS=-j4
build
strip vsftpd
install -Dm755 vsftpd /out/usr/sbin/vsftpd
install -Dm644 COPYING /out/usr/share/licenses/vsftpd/COPYING
install -Dm644 LICENSE /out/usr/share/licenses/vsftpd/LICENSE
cd /out
sha256sum usr/sbin/vsftpd > usr/share/sftpwarden/vsftpd.sha256
