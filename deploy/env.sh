# Sourced by the deploy scripts: `load_dotenv <file>` exports KEY=VALUE lines
# from a .env file without executing anything (unlike `source .env`, where an
# unquoted value with a space would run its second word as a command). Strips one
# pair of matching quotes, skips comments, and never overrides a variable that
# is already set (systemd's EnvironmentFile wins), same as crm/config.py.
load_dotenv() {
    local f="$1" line key val
    [ -f "$f" ] || return 0
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line#"${line%%[![:space:]]*}"}"
        case "$line" in ''|'#'*) continue ;; esac
        case "$line" in *=*) ;; *) continue ;; esac
        key="${line%%=*}"
        val="${line#*=}"
        val="${val#"${val%%[![:space:]]*}"}"
        val="${val%"${val##*[![:space:]]}"}"
        key="${key%"${key##*[![:space:]]}"}"
        case "$key" in ''|[0-9]*|*[!A-Za-z0-9_]*) continue ;; esac
        if [ ${#val} -ge 2 ]; then
            case "$val" in
                \"*\"|\'*\') val="${val:1:${#val}-2}" ;;
            esac
        fi
        if [ -z "${!key+x}" ]; then
            export "$key=$val"
        fi
    done < "$f"
}
