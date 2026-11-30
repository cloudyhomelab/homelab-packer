#!/bin/sh
# Creates the pocket-id login source, or resets an existing one to these settings: the source
# lives in the database, and this keeps it matching the repo, a rotated secret included.
set -eu

id=$(podman exec forgejo forgejo admin auth list \
  | awk -v name="$OIDC_SOURCE_NAME" 'NR > 1 && $2 == name { print $1 }')

if [ -n "$id" ]; then
  set -- update-oauth --id "$id"
else
  set -- add-oauth
fi

podman exec forgejo forgejo admin auth "$@" \
  --name "$OIDC_SOURCE_NAME" \
  --provider openidConnect \
  --auto-discover-url "$OIDC_DISCOVERY_URL" \
  --key "$OAUTH2_CLIENT_ID" \
  --secret "$OAUTH2_CLIENT_SECRET" \
  --scopes openid --scopes email --scopes profile --scopes groups \
  --group-claim-name groups \
  --admin-group admin \
  --skip-local-2fa
