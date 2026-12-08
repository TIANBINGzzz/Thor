#!/bin/sh
# 在部署主机上运行，由云效从本次拉取的 Runtime 镜像取出。
set -eu
set +x
umask 077
[ "$#" -eq 5 ] || { [ "$#" -eq 6 ] && [ "$6" = restore ]; } || {
    echo 'Usage: acr-deploy.sh IMAGE CONTAINER_NAME HOST_PORT DATA_DIR APPLICATION_FILE [restore]' >&2
    exit 2
}

image=$(docker image inspect --format '{{.Id}}' "$1")
container_name=$2
host_port=$3
data_directory=$(cd "$4" && pwd -P)
[ -f "$5" ] || { echo 'Missing Runtime application YAML.' >&2; exit 1; }
application_file=$(cd "$(dirname "$5")" && pwd -P)/$(basename "$5")
initial_config_file=${CCSDK_INITIAL_CONFIG_FILE:-/dev/null}

mount_run='/app/.scribe-runs'
mount_config='/app/config/application.yml'
exec 9>"${data_directory}.deploy.lock"
flock -n 9 || { echo 'Another deployment is running.' >&2; exit 1; }
pending_file="${data_directory}.migration-pending"

maintenance() {
    docker run --rm --pull never --network=host \
        -v "$data_directory:$mount_run" -v "$application_file:$mount_config:ro" "$@"
}

containers=$(docker container ls --all --format '{{.Names}} {{.ID}}')
previous=$(printf '%s\n' "$containers" | awk -v name="$container_name" '$1 == name {print $2}')
was_running=false
if [ -n "$previous" ]; then
    previous_data=$(docker container inspect --format '{{range .Mounts}}{{if eq .Destination "/app/.scribe-runs"}}{{.Source}}{{end}}{{end}}' "$previous")
    if [ -z "$previous_data" ] || [ "$(cd "$previous_data" && pwd -P)" != "$data_directory" ]; then
        echo 'Existing Runtime uses a different data directory.' >&2
        exit 1
    fi
    was_running=$(docker container inspect --format '{{.State.Running}}' "$previous")
fi

check_no_running_writer() {
    running=$(docker container ls --quiet) || return 1
    if [ -z "$running" ]; then return; fi
    # 参数是 Docker 列出的容器 ID。对全部可写挂载检查同目录和重叠路径。
    mounts=$(docker container inspect --format '{{range .Mounts}}{{if .RW}}{{println .Source}}{{end}}{{end}}' $running) || return 1
    while IFS= read -r source; do
        [ -n "$source" ] || continue
        case "${source%/}/" in
            "${data_directory%/}/"*) echo 'The data directory is still in use.' >&2; return 1 ;;
        esac
        case "${data_directory%/}/" in
            "${source%/}/"*) echo 'The data directory is still in use.' >&2; return 1 ;;
        esac
    done <<EOF
$mounts
EOF
}

if [ -e "$pending_file" ]; then
    backup_directory=$(cat "$pending_file")
    [ "${6:-}" = restore ] || {
        echo "A previous migration requires restore from $backup_directory." >&2
        exit 1
    }
    [ "$(cat "$backup_directory/migration-image")" = "$image" ] || {
        echo 'Use the image that took the pending backup to restore it.' >&2
        exit 1
    }
    [ "$(cat "$backup_directory/previous-container")" = "$previous" ] || {
        echo 'Restore requires the original container name to refer to the backed-up Runtime.' >&2
        exit 1
    }
    if [ "$was_running" = true ]; then docker stop "$previous" >/dev/null; fi
    check_no_running_writer
    maintenance --user 0:0 -v "$backup_directory:/maintenance-backup" \
        "$image" restore /maintenance-backup --volume-name "$container_name"
    rm -- "$pending_file"
    if [ -n "$previous" ]; then docker start "$previous" >/dev/null; fi
    exit 0
fi
if [ "${6:-}" = restore ]; then echo 'No pending migration to restore.' >&2; exit 1; fi

migration_status=$(maintenance "$image" --migration-status)
backup_directory=
case "$migration_status" in
    up-to-date)
        maintenance "$image" --check ;;
    upgrade-required)
        [ -r "$initial_config_file" ] || { echo 'Initial configuration file unreadable.' >&2; exit 1; }
        backup_root=${CCSDK_MIGRATION_BACKUP_ROOT:-${data_directory}.migration-backups}
        mkdir -p "$backup_root"
        backup_root=$(cd "$backup_root" && pwd -P)
        backup_directory=$(mktemp -d "$backup_root/auto.XXXXXXXX") ;;
    *)
        echo 'Invalid migration status from Runtime image.' >&2
        exit 1 ;;
esac

candidate=
previous_renamed=false
migration_started=false
on_failure() {
    result=$?
    if [ "$result" -eq 0 ]; then return; fi
    if [ -n "$candidate" ]; then docker rm -f "$candidate" >/dev/null || true; fi
    if [ "$previous_renamed" = true ]; then docker rename "$previous" "$container_name" || true; fi
    # 一旦尝试迁移，数据库可能已改变。先恢复成对快照，再启动旧镜像。
    if [ "$migration_started" = true ]; then
        echo "Deployment failed after migration started. Restore both stores from $backup_directory before starting the old Runtime." >&2
    elif [ "$was_running" = true ]; then
        docker start "$previous" >/dev/null || true
    fi
}
trap on_failure EXIT
trap 'exit 1' HUP INT TERM

if [ "$was_running" = true ]; then docker stop "$previous" >/dev/null; fi
if [ "$migration_status" = upgrade-required ]; then
    check_no_running_writer
    previous_image=
    if [ -n "$previous" ]; then
        previous_image=$(docker container inspect --format '{{.Image}}' "$previous")
    fi
    maintenance --user 0:0 -v "$backup_directory:/maintenance-backup" \
        "$image" backup /maintenance-backup --volume-name "$container_name"
    printf '%s\n' "$previous_image" > "$backup_directory/previous-image"
    printf '%s\n' "$previous" > "$backup_directory/previous-container"
    printf '%s\n' "$image" > "$backup_directory/migration-image"
    printf '%s\n' "$backup_directory" > "$pending_file.tmp"
    mv -- "$pending_file.tmp" "$pending_file"
    echo "Backup complete: $backup_directory"
    migration_started=true
    maintenance -i "$image" upgrade < "$initial_config_file"
    maintenance "$image" --check
fi

if [ -n "$previous" ]; then
    docker rename "$previous" "${container_name}-previous-$$"
    previous_renamed=true
fi
candidate=$(docker create --pull never --name "$container_name" --restart unless-stopped --network=host \
    -v "$data_directory:$mount_run" -v "$application_file:$mount_config:ro" "$image")
docker start "$candidate" >/dev/null

attempt=0
while :; do
    state=$(docker container inspect --format '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}' "$candidate")
    if [ "$state" = 'running healthy' ] &&
        curl --noproxy '*' -fsS --max-time 2 "http://127.0.0.1:$host_port/health" >/dev/null 2>&1; then
        break
    fi
    attempt=$((attempt + 1))
    if [ "$attempt" -ge 30 ]; then
        echo 'Runtime health check failed.' >&2
        exit 1
    fi
    sleep 2
done

if [ "$migration_started" = true ]; then rm -- "$pending_file"; fi
trap - EXIT HUP INT TERM
if [ -n "$previous" ]; then
    docker rm "$previous" >/dev/null || echo 'The stopped previous container was retained.' >&2
fi
echo "Runtime deployed: $container_name ($1)"
