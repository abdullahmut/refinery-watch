# Sourced by the job scripts. load_env FILE exports each KEY=value line of FILE without running
# it as shell. Quoted values lose their quotes; in an unquoted value " #" starts a comment.
# Values are never printed. RW_ENV_KEYS lists the keys that were set, in file order.

RW_PROTECTED='^(PATH|BASH_ENV|ENV|HOME|SHELL|IFS|PS4|CDPATH|SHELLOPTS|BASHOPTS|LD_[A-Z0-9_]*|PYTHON[A-Z0-9_]*|RW_[A-Z0-9_]*)$'

load_env() {
  local file="$1" line key value
  RW_ENV_KEYS=""
  if [ ! -f "$file" ]; then
    echo "env file not found: $file" >&2
    return 2
  fi
  while IFS= read -r line || [ -n "$line" ]; do
    while [[ "$line" == *$'\r' ]]; do line="${line%$'\r'}"; done
    case "$line" in '' | '#'*) continue ;; esac
    line="${line#export }"
    [[ "$line" == *=* ]] || continue
    key="${line%%=*}"
    value="${line#*=}"
    [[ "$key" =~ ^[A-Z][A-Z0-9_]*$ ]] || continue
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
    export "$key=$value"
    case " $RW_ENV_KEYS " in
      *" $key "*) ;;
      *) RW_ENV_KEYS="${RW_ENV_KEYS:+$RW_ENV_KEYS }$key" ;;
    esac
  done <"$file"
  export RW_ENV_KEYS
}
