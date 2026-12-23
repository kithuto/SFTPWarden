#!/bin/sh
# Run only in the disposable build stage. No test accounts or keys enter the runtime.
set -eu
umask 077
work=$(mktemp -d)
trap 'test -z "${pid:-}" || kill "$pid" 2>/dev/null || true; rm -rf "$work"' EXIT
cd "$work"
mkdir -p /run/sftpwarden/sessions
mkdir -m 755 /data/jail
groupadd sftpwarden_users
groupadd -g 49000 swf.49000
useradd -M -d /data/jail -s /sbin/nologin -G sftpwarden_users,swf.49000 -p '*' probe
mkdir /data/jail/upload
chown root:swf.49000 /data/jail/upload
chmod 2770 /data/jail/upload
ssh-keygen -q -t ed25519 -N '' -f host
ssh-keygen -q -t ed25519 -N '' -f client
install -m 644 client.pub /etc/sftpwarden/authorized_keys/probe
fp=$(ssh-keygen -lf client.pub | awk '{print $2}')
echo "probe $(id -u probe) $(id -g probe) 49000 sftpwarden_users key $fp 0 - /data/jail" >/run/sftpwarden/access
sed '/^HostKey /d' /etc/ssh/sshd_config > config
echo "127.0.0.1 $(cat host.pub)" > known
/usr/sbin/sshd -D -e -o ListenAddress=127.0.0.1 -f "$work/config" -h "$work/host" &
pid=$!
for i in 1 2 3 4 5; do
    test -s /run/sshd.pid && break
    sleep 1
done
echo data > restrictive
printf 'mkdir /upload/sub\nput restrictive /upload/sub/document\n' | \
    sftp -b - -i client -oIdentitiesOnly=yes -oUserKnownHostsFile=known \
         -oStrictHostKeyChecking=yes -oConnectTimeout=5 probe@127.0.0.1
test "$(stat -c '%g:%a' /data/jail/upload/sub)" = 49000:2770
test "$(stat -c '%g:%a' /data/jail/upload/sub/document)" = 49000:660
cmp restrictive /data/jail/upload/sub/document
cd /
sha256sum -c usr/lib/ssh/sshd-session.sha256
touch /qualified
