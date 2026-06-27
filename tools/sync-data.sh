#!/bin/bash
# sync-data.sh — push/pull training data to/from S3
#
# The data/ folder (L2 book features, TSLA ticks, labels) is stored in
# s3://${S3_BUCKET:-your-bucket}/data/ and kept out of git because it's
# too large (~23 GB) but expensive to rebuild (years of L2 data).
#
# Usage:
#   ./tools/sync-data.sh push     - upload local data/ to S3
#   ./tools/sync-data.sh pull     - download S3 data to local data/
#   ./tools/sync-data.sh verify   - compare local vs S3 (count + size)
#   ./tools/sync-data.sh status   - show what's in S3

set -e

BUCKET="${S3_BUCKET:-your-bucket}"
S3_PATH="s3://${BUCKET}/data/"
LOCAL_PATH="data/"

# Find repo root so script works from any directory
REPO_ROOT=$(git rev-parse --show-toplevel 2>/dev/null)
if [ -z "$REPO_ROOT" ]; then
    REPO_ROOT=$(cd "$(dirname "$0")/.." && pwd)
fi
cd "$REPO_ROOT"

cmd="${1:-help}"

case "$cmd" in
    push)
        echo "Uploading $LOCAL_PATH → $S3_PATH"
        aws s3 sync "$LOCAL_PATH" "$S3_PATH" \
            --storage-class STANDARD \
            --exclude ".DS_Store" \
            --exclude "*.tmp"
        echo "Push complete."
        ;;

    pull)
        mkdir -p "$LOCAL_PATH"
        echo "Downloading $S3_PATH → $LOCAL_PATH"
        aws s3 sync "$S3_PATH" "$LOCAL_PATH"
        echo "Pull complete."
        ;;

    verify)
        local_files=$(find "$LOCAL_PATH" -type f 2>/dev/null | wc -l | tr -d ' ')
        local_size=$(find "$LOCAL_PATH" -type f -exec stat -f%z {} \; 2>/dev/null | awk '{s+=$1} END {print s+0}')
        s3_files=$(aws s3 ls "$S3_PATH" --recursive | wc -l | tr -d ' ')
        s3_size=$(aws s3 ls "$S3_PATH" --recursive --summarize | grep "Total Size" | awk '{print $3}')

        echo "             Local            S3"
        echo "Files:       $local_files             $s3_files"
        echo "Bytes:       $local_size     $s3_size"

        if [ "$local_files" = "$s3_files" ] && [ "$local_size" = "$s3_size" ]; then
            echo "MATCH"
        else
            echo "MISMATCH"
            exit 1
        fi
        ;;

    status)
        echo "Bucket: $BUCKET"
        aws s3 ls "$S3_PATH" --recursive --summarize | tail -3
        echo ""
        echo "Versioning:"
        aws s3api get-bucket-versioning --bucket "$BUCKET"
        ;;

    *)
        cat <<EOF
sync-data.sh — training data ↔ S3

Commands:
  push     upload local data/ to S3
  pull     download S3 data to local data/
  verify   compare local vs S3
  status   show S3 bucket contents and versioning

Storage: s3://${BUCKET}/data/ (versioned, private)
EOF
        ;;
esac
