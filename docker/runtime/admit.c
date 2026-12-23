/* Shared privileged admission checks for sshd-session and vsftpd PAM.
 * Only the root monitor / PAM parent may issue a session receipt. */
#include <sys/file.h>
#include <sys/stat.h>
#include <fcntl.h>
#include <grp.h>
#include <pwd.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <openssl/crypto.h>
#include <openssl/sha.h>

#define SW_RUN "/run/sftpwarden/"
#define SW_SIZE 128

static int
sw_receipt(const char *user, const char *kind, const char *id)
{
    char path[128], tmp[128], buf[4096], *field, *end;
    int fd, ok = 0;
    FILE *statfile = fopen("/proc/self/stat", "re");
    if (!statfile)
        return 0;
    if (!fgets(buf, sizeof buf, statfile)) {
        fclose(statfile);
        return 0;
    }
    fclose(statfile);
    if (!(end = strrchr(buf, ')')))
        return 0;
    field = strtok_r(end + 1, " ", &end);
    for (int i = 3; field && i < 22; i++)
        field = strtok_r(NULL, " ", &end);
    if (!field)
        return 0;
    snprintf(path, sizeof path, SW_RUN "sessions/%d", getpid());
    snprintf(tmp, sizeof tmp, SW_RUN "sessions/.%d", getpid());
    fd = open(tmp, O_CREAT|O_TRUNC|O_NOFOLLOW|O_WRONLY|O_CLOEXEC, 0600);
    if (fd < 0)
        return 0;
    int len = snprintf(buf, sizeof buf, "%s %s %s %s\n", field, user, kind, id);
    if (len > 0 && (size_t)len < sizeof buf && write(fd, buf, len) == len)
        ok = 1;
    if (close(fd) || !ok || rename(tmp, path)) {
        unlink(tmp);
        return 0;
    }
    return 1;
}

static int
sw_identity(const char *user, unsigned uid, unsigned gid,
            unsigned shared, const char *login, const char *home)
{
    struct stat st;
    struct passwd *pw = getpwnam(user);
    if (!pw || !uid || pw->pw_uid != uid || pw->pw_gid != gid ||
        strcmp(pw->pw_dir, home) || strcmp(pw->pw_shell, "/sbin/nologin") ||
        lstat(home, &st) || !S_ISDIR(st.st_mode) || st.st_uid || (st.st_mode & 022))
        return 0;
    struct group *gr = getgrnam(login);
    if (!gr || !gr->gr_gid || gr->gr_gid == gid)
        return 0;
    gid_t groups[4], access = gr->gr_gid;
    int count = 4, found = 0;
    if (getgrouplist(user, gid, groups, &count) < 0 || count != (shared ? 3 : 2))
        return 0;
    for (int i = 0; i < count; i++) {
        if (groups[i] == access) found |= 1;
        if (groups[i] == gid) found |= 2;
        if (shared && groups[i] == shared) found |= 4;
    }
    return found == (shared ? 7 : 3);
}

struct sw_grant {
    char line[8192], token[128], hash[512];
};

/* Preserve the entire grant, including the Linux identity and jail. */
static int
sw_lookup(const char *user, const char *kind, const char *id, struct sw_grant *grant)
{
    char name[128], group[128], type[16], *line = grant->line;
    unsigned uid, gid, shared;
    long long expires;
    int offset, ok = 0;
    FILE *policy = fopen(SW_RUN "access", "re");
    if (!policy)
        return 0;
    while (fgets(line, sizeof grant->line, policy)) {
        if (!strchr(line, '\n'))
            break;
        line[strcspn(line, "\n")] = 0;
        if (sscanf(line, "%127s %u %u %u %127s %15s %127s %lld %511s %n",
                   name, &uid, &gid, &shared, group, type, grant->token, &expires,
                   grant->hash, &offset) != 9)
            break;
        if (strcmp(user, name) || strcmp(type, kind) || (id && strcmp(id, grant->token)))
            continue;
        if ((expires && time(NULL) >= expires) ||
            !sw_identity(user, uid, gid, shared, group, line + offset))
            break;
        ok = 1;
        break;
    }
    fclose(policy);
    return ok;
}

static int
sw_issue(const char *user, const char *kind, const char *id, const char *password)
{
    int fd = open(SW_RUN, O_DIRECTORY|O_RDONLY|O_NOFOLLOW|O_CLOEXEC);
    if (fd < 0)
        return 0;
    struct sw_grant grant;
    int ok = flock(fd, LOCK_SH) == 0 && sw_lookup(user, kind, id, &grant);
#ifdef SW_PAM
    /* Concurrent password checks must not starve expiry or revocation.
     * Reopen the policy under lock after crypt() and reject any grant change. */
    if (ok && flock(fd, LOCK_UN) == 0 && password && *password &&
        !strncmp(grant.hash, "$6$", 3)) {
        char *check = crypt(password, grant.hash);
        struct sw_grant current;
        ok = check && strlen(check) == strlen(grant.hash) &&
             !CRYPTO_memcmp(check, grant.hash, strlen(grant.hash)) &&
             flock(fd, LOCK_SH) == 0 && sw_lookup(user, kind, id, &current) &&
             !strcmp(grant.line, current.line);
    } else {
        ok = 0;
    }
#endif
    if (ok)
        ok = sw_receipt(user, kind, grant.token);
    close(fd);
    return ok;
}

#ifdef SW_PAM
#include <security/pam_modules.h>
#include <security/pam_ext.h>

PAM_EXTERN int
pam_sm_authenticate(pam_handle_t *pamh, int flags, int argc, const char **argv)
{
    const char *user = NULL, *pass = NULL;
    if (pam_get_user(pamh, &user, NULL) != PAM_SUCCESS || !user ||
        pam_get_authtok(pamh, PAM_AUTHTOK, &pass, NULL) != PAM_SUCCESS ||
        !sw_issue(user, "ftp", NULL, pass))
        return PAM_AUTH_ERR;
    return PAM_SUCCESS;
}
#else
static char sw_credential[SW_SIZE];
static const char *sw_kind;

int
sw_auth(const char *user, const char *fp, const char *verifier)
{
    if (fp) {
        if (strlen(fp) >= sizeof sw_credential)
            return 0;
        strcpy(sw_credential, fp);
        sw_kind = "key";
    } else {
        unsigned char digest[SHA256_DIGEST_LENGTH];
        if (!SHA256((const unsigned char *)verifier, strlen(verifier), digest))
            return 0;
        for (size_t i = 0; i < sizeof digest; i++)
            snprintf(sw_credential + i * 2, 3, "%02x", digest[i]);
        sw_kind = "ssh";
    }
    return sw_issue(user, sw_kind, sw_credential, NULL);
}

int
sw_channel(const char *user)
{
    struct sw_grant grant;
    return sw_kind && sw_lookup(user, sw_kind, sw_credential, &grant);
}
#endif
