# shellcheck shell=bash
# Issue #321: source at the top of a test file, before its own exports. Drops secret-shaped variables from the
# caller's environment (the rule of secret_env_name in test/run_all.py: a TOKEN, SECRET, KEY, PASSWORD, PAT, AUTH or
# CREDENTIAL part, or TOKEN, SECRET, PASSWORD, PASSWD, APIKEY or CREDENTIAL anywhere in the name) unless named in
# TAFK_TEST_KEEP_ENV, and the per-user config overrides (#613), and sets umask 077, so a file run directly gets what
# run_all.py gives it. Bash 3.2 safe.
_tafk_keep=" $(printf '%s' "${TAFK_TEST_KEEP_ENV:-}" | tr ',' ' ') "
for _tafk_v in $(compgen -e); do
  case "$_tafk_keep" in *" $_tafk_v "*) continue ;; esac
  _tafk_u=$(printf '%s' "$_tafk_v" | tr '[:lower:]' '[:upper:]')
  _tafk_drop=
  case "$_tafk_u" in *TOKEN*|*SECRET*|*PASSWORD*|*PASSWD*|*APIKEY*|*CREDENTIAL*) _tafk_drop=1 ;; esac
  if [ -z "$_tafk_drop" ]; then
    case "_${_tafk_u}_" in
      *_TOKEN_*|*_TOKENS_*|*_SECRET_*|*_SECRETS_*|*_KEY_*|*_KEYS_*|*_APIKEY_*|*_PASSWORD_*|*_PASSWD_*|*_PAT_*|*_AUTH_*|*_CREDENTIAL_*|*_CREDENTIALS_*) _tafk_drop=1 ;;
    esac
  fi
  [ -n "$_tafk_drop" ] && unset "$_tafk_v"
done
# issue #613: the per-user config overrides (run_all.py USER_CONFIG_VARS) go too, so the test's own scratch HOME decides
# every config path; a test that wants one sets it after this line
for _tafk_v in CODEX_HOME XDG_CONFIG_HOME XDG_STATE_HOME XDG_DATA_HOME XDG_CACHE_HOME CLAUDE_CONFIG_DIR KIRO_HOME \
  OPENCODE_CONFIG OPENCODE_CONFIG_DIR; do
  case "$_tafk_keep" in *" $_tafk_v "*) continue ;; esac
  unset "$_tafk_v"
done
unset _tafk_keep _tafk_v _tafk_u _tafk_drop
umask 077
