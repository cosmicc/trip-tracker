#!/usr/bin/env sh
# Generate browser-only policy. A bad list must not disable OwnTracks ingestion.
set -eu
set -f  # Do not expand tokens from environment settings as filenames.

access_file="${WEB_ACCESS_CONF_PATH:-/etc/nginx/includes/web-access.conf}"
mkdir -p "$(dirname "${access_file}")"

# Both tables are evaluated only by the browser locations.
# Keep nginx variables literal and split comma/whitespace lists with globbing off.
# shellcheck disable=SC2016,SC2046
render_policy() {
    printf 'geo $remote_addr $trip_tracker_web_peer {\n'
    set -- $(printf '%s' "${WEB_TRUSTED_PROXY_CIDRS:-}" | tr ',' ' ')
    if [ "$#" -eq 0 ]; then
        case "${WEB_TRUSTED_PROXY_CIDRS:-}" in *,*) return 1 ;; esac
        # Until a connector is configured, disable IP-based decisions entirely.
        printf '    default unverified;\n}\n'
        printf 'geo $trip_tracker_cf_ip $trip_tracker_web_allowed { default 1; }\n'
        echo 'WEB_TRUSTED_PROXY_CIDRS unset. Browser visitor IP filtering and automatic blocking are disabled.' >&2
        return 0
    else
        printf '    default deny;\n'
        for cidr in "$@"; do
            # nginx will check address syntax and prefix length. Disallow
            # trust-all and configuration tokens before emitting directives.
            case "$cidr" in *[!0-9a-fA-F:./]*|*/0*) return 1 ;; esac
            printf '    %s tunnel;\n' "$cidr"
        done
    fi
    printf '}\n'

    printf 'geo $trip_tracker_cf_ip $trip_tracker_web_allowed {\n'
    set -- $(printf '%s' "${WEB_ALLOWED_CIDRS:-}" | tr ',' ' ')
    if [ "$#" -eq 0 ] || { [ "$#" -eq 1 ] && [ "$1" = all ]; }; then
        case "${WEB_ALLOWED_CIDRS:-}" in *,*) return 1 ;; esac
        printf '    default 1;\n'
    else
        printf '    default 0;\n'
        for cidr in "$@"; do
            case "$cidr" in *[!0-9a-fA-F:./]*) return 1 ;; esac
            printf '    %s 1;\n' "$cidr"
        done
    fi
    printf '}\n'
}

# Test only the generated tables, independently of upstream DNS or availability.
# Reject nginx warnings too (e.g. a prefix silently widened by dropping host bits).
workdir=$(mktemp -d)
trap 'rm -rf "$workdir"' EXIT
cat > "$workdir/check.conf" <<'CONF'
pid nginx.pid;
error_log stderr;
events {}
http {
    access_log off;
    client_body_temp_path body;
    proxy_temp_path proxy;
    fastcgi_temp_path fastcgi;
    uwsgi_temp_path uwsgi;
    scgi_temp_path scgi;
    map $remote_addr $trip_tracker_cf_ip { default $remote_addr; }
    include rules.conf;
}
CONF

if render_policy > "$workdir/rules.conf" &&
    nginx -tq -e stderr -p "$workdir/" -c check.conf 2> "$workdir/check.log" &&
    ! grep -q '\[warn\]' "$workdir/check.log"; then
    cat "$workdir/rules.conf" > "$access_file"
else
    echo 'Invalid WEB_TRUSTED_PROXY_CIDRS or WEB_ALLOWED_CIDRS. Browser access denied.' >&2
    cat > "$access_file" <<'CONF'
geo $remote_addr $trip_tracker_web_peer { default deny; }
geo $trip_tracker_cf_ip $trip_tracker_web_allowed { default 0; }
CONF
fi
