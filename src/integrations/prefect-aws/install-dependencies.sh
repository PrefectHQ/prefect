#!/bin/sh
set -eu

if [ "$#" -ne 2 ]; then
    printf 'Usage: %s PREFECT_VERSION PREFECT_AWS_VERSION\n' "$0" >&2
    exit 2
fi

prefect_version=$1
prefect_aws_version=$2
normalized_prefect_aws_version=$(python -c '
from packaging.version import InvalidVersion, Version
import sys

try:
    print(Version(sys.argv[1]))
except InvalidVersion:
    print(sys.argv[1])
' "$prefect_aws_version")
missing_version_diagnostic="Because there is no version of prefect-aws==$normalized_prefect_aws_version "
max_attempts=5
attempt=1
delay=15
install_log=$(mktemp)
trap 'rm -f "$install_log"' EXIT

while :; do
    if [ "$attempt" -eq 1 ]; then
        if uv pip install "prefect==$prefect_version" "prefect-aws==$prefect_aws_version" >"$install_log" 2>&1; then
            cat "$install_log"
            exit 0
        else
            install_status=$?
        fi
    elif uv pip install --refresh-package prefect-aws "prefect==$prefect_version" "prefect-aws==$prefect_aws_version" >"$install_log" 2>&1; then
        cat "$install_log"
        exit 0
    else
        install_status=$?
    fi

    cat "$install_log"
    if [ "$attempt" -ge "$max_attempts" ] || ! grep -Fq "$missing_version_diagnostic" "$install_log"; then
        exit "$install_status"
    fi

    printf 'prefect-aws==%s was not visible in the package index (attempt %s/%s); retrying in %s seconds.\n' \
        "$prefect_aws_version" "$attempt" "$max_attempts" "$delay"
    sleep "$delay"
    attempt=$((attempt + 1))
    delay=$((delay * 2))
done
