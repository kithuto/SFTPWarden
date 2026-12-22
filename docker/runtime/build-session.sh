#!/bin/sh
# The APKBUILD digest authenticates both the source list and Alpine's build flags.
set -eu
revision=1d539b51c094bb2ea3ddaaa6a4b49d7ab64d22a0
base=https://raw.githubusercontent.com/alpinelinux/aports/$revision/main/openssh
fetch() { curl --fail --silent --show-error --location --retry 4 --proto '=https' "$1" -o "$2"; }
fetch "$base/APKBUILD" APKBUILD
echo 'be9c93682a6a676d5b8b30b4f51d40b39caa2ca8f5ca5ceebbdc7f9052a533f2  APKBUILD' | sha256sum -c -
srcdir=$PWD
BOOTSTRAP=
APORTS_BOOTSTRAP=
subpackages=
. ./APKBUILD
test "$pkgver-r$pkgrel" = "$OPENSSH_VERSION"
printf '%s\n' "$sha512sums" | sed '/^$/d' > checksums
test "$(wc -l < checksums)" -eq 25
fetch "https://cdn.openbsd.org/pub/OpenBSD/OpenSSH/portable/openssh-$_myver.tar.gz" "openssh-$_myver.tar.gz"
awk '!/\.tar\.gz$/ {print $2}' checksums | xargs -P 5 -n1 sh -ec '
    curl --fail --silent --show-error --location --retry 4 --proto "=https" "$0/$1" -o "$1"
' "$base"
sha512sum -c checksums
tar -xzf "openssh-$_myver.tar.gz"
cd "$builddir"
for file in $source; do
    case "$file" in
        *.patch) patch --batch --forward --fuzz=0 -p1 < "../$file" ;;
    esac
done
patch --batch --forward --fuzz=0 -p1 < /shared-sftp.patch > /tmp/patch-log
cp /admit.c .
patch --batch --forward --fuzz=0 -p1 < /admission.patch >> /tmp/patch-log
if grep -E 'offset|fuzz' /tmp/patch-log; then exit 1; fi
CBUILD=$(gcc -dumpmachine)
CHOST=$CBUILD
CFLAGS="-Os -fstack-protector-strong -fstack-clash-protection -D_FORTIFY_SOURCE=2 -fPIE"
LDFLAGS="-Wl,-z,now,-z,relro -pie"
_do_configure --without-kerberos5 --without-pam --with-security-key-builtin
make -j4 sshd-session
strip sshd-session
install -Dm755 sshd-session /out/usr/lib/ssh/sshd-session
install -Dm644 LICENCE /out/usr/share/licenses/sftpwarden/openssh-LICENCE
cd /out
sha256sum usr/lib/ssh/sshd-session > usr/lib/ssh/sshd-session.sha256
printf '%s\n' "$OPENSSH_VERSION" > usr/lib/ssh/sshd-session.version
