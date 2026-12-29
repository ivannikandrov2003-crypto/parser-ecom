#!/usr/bin/env bash
# Retry the same local image and tag. Only a successful push can produce a CD output.
push_image() {
  local image=$1 delay status
  for delay in 10 20 40; do
    if docker push "$image"; then
      return 0
    else
      status=$?
    fi
    echo "docker push $image failed (exit $status). Retrying in ${delay}s." >&2
    sleep "$delay" || return 1
  done
  docker push "$image"
}
