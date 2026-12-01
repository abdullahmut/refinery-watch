# Sourced by the job scripts. load_env FILE exports each KEY=value line of FILE without running
# it as shell. Quoted values lose their quotes; in an unquoted value " #" starts a comment.
# Values never contain $ or \ and there are no spaces around =. Values are never printed: a
# dropped key is named, a malformed line is given by number. RW_ENV_KEYS lists the keys that
# were set, in file order.

# Keys that change how the shell, the wrappers, curl or docker behave are never taken from the file.
RW_PROTECTED='^(PATH|BASH_ENV|ENV|HOME|SHELL|IFS|PS4|CDPATH|SHELLOPTS|BASHOPTS|BASH_[A-Z0-9_]*|POSIXLY_CORRECT|TZ|TMPDIR|LD_[A-Z0-9_]*|PYTHON[A-Z0-9_]*|RW_[A-Z0-9_]*|[A-Z0-9_]*_PROXY|CURL_[A-Z0-9_]*|SSL_CERT_[A-Z0-9_]*|DOCKER_[A-Z0-9_]*|BACKUP_STAMP|XDG_CONFIG_HOME|OPENSSL_CONF|SSLKEYLOGFILE)$'

load_env() {
  local file="$1" line key value n=0
  RW_ENV_KEYS=""
  if [ ! -f "$file" ]; then
    echo "env file not found: $file" >&2
    return 2
  fi
  while IFS= read -r line || [ -n "$line" ]; do
    n=$((n + 1))
    while [[ "$line" == *$'\r' ]]; do line="${line%$'\r'}"; done
    case "$line" in '' | '#'*) continue ;; esac
    line="${line#export }"
    key="${line%%=*}"
    if [[ "$line" != *=* ]] || ! [[ "$key" =~ ^[A-Z][A-Z0-9_]*$ ]]; then
      echo "env: line $n of $file is not KEY=value, skipped" >&2
      continue
    fi
    value="${line#*=}"
    if [[ "$key" =~ $RW_PROTECTED ]]; then
      echo "env: $key in $file is ignored" >&2
      continue
    fi
    if [[ "$value" =~ ^\"([^\"]*)\"[[:space:]]*(#.*)?$ ]]; then
      value="${BASH_REMATCH[1]}"
    elif [[ "$value" =~ ^\'([^\']*)\'[[:space:]]*(#.*)?$ ]]; then
      value="${BASH_REMATCH[1]}"
    else
      value="${value%%[[:space:]]#*}"
      value="${value%"${value##*[![:space:]]}"}"
    fi
    if [[ "$value" == *'$'* || "$value" == *'\'* ]]; then
      echo "env: $key in $file holds \$ or \\; it is kept as written, check it" >&2
    fi
    export "$key=$value"
    case " $RW_ENV_KEYS " in
      *" $key "*) ;;
      *) RW_ENV_KEYS="${RW_ENV_KEYS:+$RW_ENV_KEYS }$key" ;;
    esac
  done <"$file"
  export RW_ENV_KEYS
}
