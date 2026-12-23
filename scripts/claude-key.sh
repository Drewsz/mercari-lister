# shellcheck shell=bash
# Sourced by start.sh and eval.sh. The callers turn tracing off and clear `key` first.
#
# load_claude_key REGION SECRET_ID TRIES
# Sets `key`, or leaves it empty and sets `reason`: login, network, refused, no_cli or history.
# AWS's own error text is never shown: it can name the secret.

_ask_aws() {
    key="$(aws secretsmanager get-secret-value --region "$1" --secret-id "$2" \
        --query SecretString --output text --no-cli-pager \
        --cli-connect-timeout 10 --cli-read-timeout 20 2>/dev/null </dev/null)" && return 0
    key=""
    # Ask again for the reason only; this call returns no key.
    problem="$(aws sts get-caller-identity --region "$1" --no-cli-pager \
        --cli-connect-timeout 10 --cli-read-timeout 20 2>&1 >/dev/null </dev/null)"
    return 1
}

# shellcheck disable=SC2034  # `reason` is for the caller
load_claude_key() {
    local tries=0 problem=""
    key=""
    reason=""
    command -v aws >/dev/null || { reason=no_cli; return; }
    # With this setting on, the AWS tool writes every answer, the key too, into a file.
    if [ "$(aws configure get cli_history 2>/dev/null </dev/null)" = enabled ]; then
        reason=history
        return
    fi
    until _ask_aws "$1" "$2"; do
        case "$problem" in
            "") reason=refused; return ;;  # the login works, so it is the entry or the rights
            *onnect* | *imeout* | *"timed out"* | *resolve*) reason=network ;;
            *) reason=login; return ;;
        esac
        tries=$((tries + 1))              # just after login or waking the network may be down
        [ "$tries" -ge "$3" ] && return
        sleep 30
    done
    reason=""
    case "$key" in
        *[[:space:]]*) key=""; reason=refused ;;
        sk-ant-?*) ;;
        *) key=""; reason=refused ;;
    esac
}
