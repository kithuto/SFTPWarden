# Preview a shared SFTP project

Run this POSIX shell exercise with the 1.5 CLI. It uses a temporary
management home, makes no connections and opens no ports. Both previews
leave the saved project unchanged. Only the folder definition is saved.
The temporary project is removed when the subshell exits.

```bash
(
  set -eu
  umask 077
  work=$(mktemp -d)
  trap 'rm -rf -- "$work"' EXIT
  export SFTPWARDEN_HOME="$work/home" SFTPWARDEN_NO_UPDATE_CHECK=1
  cd "$work"
  sftpwarden init team --root "$work/project" --provider yaml --user-schema 3 --no-password-manager --yes
  sftpwarden folder create acme --shared --upload-dir upload --dry-run
  sftpwarden folder create acme --shared --upload-dir upload
  sftpwarden validate --config "$work/project/sftpwarden.yaml"
  sftpwarden config ftp --transport explicit_tls --host 127.0.0.1 --port 30210 \
    --passive-min-port 30211 --passive-max-port 30226 --advertised-address files.example.org \
    --certificate-ref /srv/tls/tls.crt --private-key-ref /srv/tls/tls.key --dry-run --yes </dev/null
  sftpwarden config ftp.transport
)
```

Expect `off` at the end. The certificate paths are placeholders. For real
accounts, follow [Alice, Bob and Carol](../../docs/shared-folders.md).
Keep SFTP as the only protocol unless a partner requires
[legacy compatibility](../../docs/legacy-ftp.md).
