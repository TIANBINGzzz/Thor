#!/bin/sh
set -eu
set +x
: "${CCSDK_CONFIG_DIRECTORY:?Set a persistent host configuration directory}"
if [ "${CCSDK_SMOKE_TEST:-0}" = 1 ]; then
    : "${CCSDK_SMOKE_TENANT:?Set an explicit smoke test identity}"
fi
cd "$(dirname "$0")"
docker version --format '{{.Server.Os}}/{{.Server.Arch}}'
compose_version=$(docker compose version --short)
case "$compose_version" in
    2.*|v2.*)
        minor=$(printf '%s' "$compose_version" | cut -d. -f2)
        [ "$minor" -ge 30 ] || { echo 'Docker Compose >=2.30 is required.' >&2; exit 1; } ;;
    [3-9].*|v[3-9].*) ;;
    *) echo 'Docker Compose >=2.30 is required.' >&2; exit 1 ;;
esac
umask 077
mkdir -p "$CCSDK_CONFIG_DIRECTORY"
config_directory=$(cd "$CCSDK_CONFIG_DIRECTORY" && pwd -P)
export CCSDK_CONFIG_DIRECTORY="$config_directory"
application_file=${CCSDK_APPLICATION_FILE:-$config_directory/application.production.yml}
[ -f "$application_file" ] || { echo "Missing application.production.yml." >&2; exit 1; }
application_parent=$(cd "$(dirname "$application_file")" && pwd -P)
export CCSDK_APPLICATION_FILE="$application_parent/$(basename "$application_file")"
initial_config_file=${CCSDK_INITIAL_CONFIG_FILE:-}
if [ -n "$initial_config_file" ]; then
    case "$initial_config_file" in
        /*) ;;
        *) initial_config_file="$(pwd -P)/$initial_config_file" ;;
    esac
fi
# Prevent two host deployment jobs from replacing the same service concurrently.
lock_file=${CCSDK_DEPLOY_LOCK_FILE:-$config_directory/deploy.lock}
exec 9>"$lock_file"
flock -n 9 || { echo 'Another deployment is running.' >&2; exit 1; }
pending_file="$lock_file.migration-pending"
if [ -e "$pending_file" ]; then
    pending_backup=$(cat "$pending_file")
    [ "$#" -eq 2 ] && [ "$1" = restore ] && [ "$(cd "$2" && pwd -P)" = "$pending_backup" ] || {
        echo "A previous migration requires deploy.sh restore with $pending_backup." >&2
        exit 1
    }
fi
if [ -n "${CCSDK_RELEASE_DIRECTORY:-}" ]; then
    release_directory=$(cd "$CCSDK_RELEASE_DIRECTORY" && pwd -P)
    (cd "$release_directory" && sha256sum --check --status SHA256SUMS)
    release_image=$(cat "$release_directory/image.ref")
    if [ -n "${CCSDK_IMAGE:-}" ] && [ "$CCSDK_IMAGE" != "$release_image" ]; then
        echo 'CCSDK_IMAGE does not match the release manifest.' >&2; exit 1
    fi
    export CCSDK_IMAGE="$release_image"
    docker load --input "$release_directory/image.tar"
    [ "$(docker image inspect --format '{{.Id}}' "$CCSDK_IMAGE")" = "$(cat "$release_directory/image.id")" ] || {
        echo 'Loaded image does not match the release image ID.' >&2; exit 1;
    }
fi
: "${CCSDK_IMAGE:?Set the imported image or CCSDK_RELEASE_DIRECTORY}"
docker image inspect "$CCSDK_IMAGE" >/dev/null

compose() { docker compose -f compose.yaml "$@"; }
if [ "$#" -eq 0 ]; then
    migration_status=$(compose run --rm -T --no-deps --pull never runtime --migration-status)
    case "$migration_status" in
        up-to-date)
            echo 'Database schema is current; skipping automatic maintenance.' ;;
        upgrade-required)
            backup_root=${CCSDK_MIGRATION_BACKUP_ROOT:-$config_directory/migration-backups}
            mkdir -p "$backup_root"
            backup_root=$(cd "$backup_root" && pwd -P)
            backup_directory=$(mktemp -d "$backup_root/auto.XXXXXXXX")
            echo "Database schema upgrade required; paired backup: $backup_directory"
            set -- upgrade "$backup_directory" ;;
        *)
            echo 'Invalid migration status from Runtime image.' >&2
            exit 1 ;;
    esac
fi
storage() {
    writers=$(docker ps -q --filter "volume=$data_volume") || return 1
    [ -z "$writers" ] || {
        echo 'The data volume is still in use by a running container.' >&2; return 1;
    }
    compose run --rm -T --no-deps --pull never --user 0:0 \
        --cap-add DAC_OVERRIDE --cap-add CHOWN --cap-add FOWNER \
        --volume "$backup_directory:/maintenance-backup" runtime "$1" /maintenance-backup \
        --volume-name "$data_volume"
}

if [ "$#" -gt 0 ]; then
    case "$1" in
        upgrade|backup|restore) action=$1 ;;
        *) echo 'Usage: deploy.sh [upgrade|backup|restore BACKUP_DIRECTORY]' >&2; exit 2 ;;
    esac
    [ "$#" -eq 2 ] || { echo 'Specify a backup directory.' >&2; exit 2; }
    if [ "$action" = upgrade ]; then
        if [ -n "$initial_config_file" ]; then
            [ -r "$initial_config_file" ] || { echo 'Initial configuration file unreadable.' >&2; exit 1; }
        else
            initial_config_file=/dev/null
        fi
    fi
    data_volume=${CCSDK_DATA_VOLUME:-ccagentsdk-runtime-data}
    previous_container=$(compose ps -aq runtime)
    if [ -n "$previous_container" ]; then
        previous_volume=$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/app/.scribe-runs"}}{{.Name}}{{end}}{{end}}' "$previous_container")
        [ "$previous_volume" = "$data_volume" ] || { echo 'Existing Runtime uses a different data volume.' >&2; exit 1; }
    fi
    if [ "$action" != restore ]; then mkdir -p "$2"; fi
    backup_directory=$(cd "$2" && pwd -P)
    previous_image_file="$backup_directory/previous-image"
    if [ "$action" = restore ]; then
        [ -f "$previous_image_file" ] && [ -d "$backup_directory/storage" ] || {
            echo 'No completed deployment backup.' >&2; exit 1;
        }
        previous_image=$(cat "$previous_image_file")
        if [ -n "$previous_image" ]; then docker image inspect "$previous_image" >/dev/null; fi
        if [ -n "${CCSDK_ROLLBACK_APPLICATION_FILE:-}" ]; then
            [ -r "$CCSDK_ROLLBACK_APPLICATION_FILE" ] || { echo 'Rollback application file unreadable.' >&2; exit 1; }
        fi
        compose stop runtime
        storage restore
        rm -f -- "$pending_file"
        if [ -z "$previous_image" ]; then echo 'Restored the pre-installation state.'; exit 0; fi
        export CCSDK_IMAGE="$previous_image"
        export CCSDK_APPLICATION_FILE="${CCSDK_ROLLBACK_APPLICATION_FILE:-$CCSDK_APPLICATION_FILE}"
    else
        [ ! -e "$previous_image_file" ] && [ ! -e "$backup_directory/storage" ] || {
            echo 'Choose a new backup directory.' >&2; exit 1;
        }
        previous_image=
        was_running=false
        if [ -n "$previous_container" ]; then
            previous_image=$(docker inspect --format '{{.Image}}' "$previous_container")
            was_running=$(docker inspect --format '{{.State.Running}}' "$previous_container")
        fi
        compose stop runtime
        if ! storage backup; then
            if [ "$was_running" = true ]; then compose start runtime; fi
            exit 1
        fi
        printf '%s\n' "$previous_image" > "$previous_image_file"
        if [ "$action" = backup ]; then
            if [ "$was_running" = true ]; then compose start runtime; fi
            exit 0
        fi
        printf '%s\n' "$backup_directory" > "$pending_file.tmp"
        mv -- "$pending_file.tmp" "$pending_file"
        echo "Backup complete: $backup_directory. To recover, run deploy.sh restore with that directory."
        compose run --rm -T --no-deps --pull never runtime upgrade < "$initial_config_file"
    fi
fi

set -- -f compose.yaml
docker compose "$@" config --quiet
docker compose "$@" run --rm -T --no-deps --pull never runtime --check
docker compose "$@" up -d --force-recreate --wait --wait-timeout 120 --pull never runtime
container_id=$(docker compose "$@" ps -q runtime)
[ -n "$container_id" ] || { echo 'Runtime container was not created.' >&2; exit 1; }
init_enabled=$(docker inspect --format '{{if .HostConfig.Init}}true{{else}}false{{end}}' "$container_id")
pids_limit=$(docker inspect --format '{{.HostConfig.PidsLimit}}' "$container_id")
memory_limit=$(docker inspect --format '{{.HostConfig.Memory}}' "$container_id")
[ "$init_enabled" = true ] || { echo 'Runtime container must use an init process.' >&2; exit 1; }
[ "$pids_limit" -gt 0 ] || { echo 'Runtime container must have a positive PID limit.' >&2; exit 1; }
[ "$memory_limit" -gt 0 ] || { echo 'Runtime container must have a positive memory limit.' >&2; exit 1; }
if [ "${CCSDK_SMOKE_TEST:-0}" = 1 ]; then
    docker compose "$@" exec -T runtime python /app/deploy/smoke.py \
        --tenant "${CCSDK_SMOKE_TENANT:?Set an explicit smoke test identity}" \
        --domain-name "${CCSDK_SMOKE_DOMAIN_NAME:?Set the smoke test school domain}"
fi
rm -f -- "$pending_file"
echo 'Deployment healthy. Java file authorization and business data acceptance remain separate checks.'
