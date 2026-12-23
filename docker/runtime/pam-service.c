/* vsftpd calls pam_setcred after authentication. Account IDs and groups
 * come from the verified system record, not from additional PAM credentials. */
#include <security/pam_modules.h>

PAM_EXTERN int
pam_sm_setcred(pam_handle_t *pamh, int flags, int argc, const char **argv)
{
    return PAM_SUCCESS;
}
