#!/usr/bin/env bash
# 빌드한 이미지로 초기화, 기동, 명령 하나, 정지를 본다 (#3785).
#
# 사용법: scripts/check_image.sh <이미지>
#
# 컨테이너는 모두 --network none으로 뜬다. 초기화의 출력에는 토큰과 복구 키가 있어
# 실패해도 찍지 않는다. 끝나면 이 스크립트가 만든 컨테이너와 볼륨만 지운다.
# CHECK_IMAGE_READY_SECONDS와 CHECK_IMAGE_POLL_SECONDS는 준비를 기다리는 초와 간격이다.
set -euo pipefail

if [ "$#" -ne 1 ] || [ -z "$1" ]; then
  echo "사용법: $0 <이미지>" >&2
  exit 2
fi

image=$1
ready_seconds=${CHECK_IMAGE_READY_SECONDS:-60}
poll_seconds=${CHECK_IMAGE_POLL_SECONDS:-1}
stop_seconds=40
config_dir=/app/config
name="ante-check-$$-$RANDOM"
init_name="$name-init"
volume="$name-config"
started=0

finish() {
  local code=$?
  trap - EXIT
  set +e
  if [ "$code" -ne 0 ] && [ "$started" -eq 1 ]; then
    echo "--- 컨테이너 로그의 꼬리" >&2
    docker logs --tail 80 "$name" >&2 2>&1
  fi
  docker rm -f "$init_name" "$name" >/dev/null 2>&1
  docker volume rm -f "$volume" >/dev/null 2>&1
  exit "$code"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

fail() {
  echo "이미지의 확인 실패: $1" >&2
  exit 1
}

# 표준 입력의 JSON에서 키 하나의 문자열을 찍는다. 문자열이 아니거나 비었으면 실패다.
json_field() {
  python3 -c '
import json, sys
try:
    value = json.load(sys.stdin)[sys.argv[1]]
except (ValueError, KeyError, TypeError):
    sys.exit(1)
if not isinstance(value, str) or not value:
    sys.exit(1)
print(value)
' "$1"
}

echo "초기화"
code=0
output=$(docker run --rm --name "$init_name" --network none \
  -v "$volume:$config_dir" --entrypoint ante "$image" \
  --format json init --dir "$config_dir" 2>/dev/null) || code=$?
[ "$code" -eq 0 ] || fail "초기화가 종료 코드 ${code}로 끝났다"
token=$(printf '%s' "$output" | json_field token) || fail "초기화의 응답에 토큰이 없다"
if [ "${GITHUB_ACTIONS:-}" = "true" ]; then
  echo "::add-mask::$token"
fi

echo "기동"
started=1
docker run -d --name "$name" --network none -v "$volume:$config_dir" "$image" \
  >/dev/null || fail "컨테이너를 띄우지 못했다"
deadline=$((SECONDS + ready_seconds))
while true; do
  running=$(docker inspect -f '{{.State.Running}}' "$name")
  logs=$(docker logs "$name" 2>&1)
  case "$logs" in
    *"Ante 준비 완료"*) break ;;
  esac
  [ "$running" = "true" ] || fail "준비되기 전에 컨테이너가 끝났다"
  [ "$SECONDS" -lt "$deadline" ] || fail "${ready_seconds}초 안에 준비되지 않았다"
  sleep "$poll_seconds"
done

# bot list는 소켓이 없으면 DB를 직접 읽어 답하므로 소켓이 있는지부터 본다.
echo "명령"
docker exec "$name" test -S "$config_dir/run/ante.sock" || fail "데몬의 소켓이 없다"
code=0
output=$(ANTE_MEMBER_TOKEN="$token" docker exec -e ANTE_MEMBER_TOKEN "$name" \
  ante --format json bot list) || code=$?
[ "$code" -eq 0 ] || fail "bot list가 종료 코드 ${code}로 끝났다: $output"
status=$(printf '%s' "$output" | json_field status) || fail "bot list의 응답에 status가 없다"
[ "$status" = "ok" ] || fail "bot list의 status가 ${status}다"

echo "정지"
docker stop -t "$stop_seconds" "$name" >/dev/null || fail "컨테이너를 멈추지 못했다"
code=$(docker inspect -f '{{.State.ExitCode}}' "$name")
[ "$code" = "0" ] || fail "정지의 종료 코드가 ${code}다"
logs=$(docker logs "$name" 2>&1)
case "$logs" in
  *"Ante 종료 완료"*) ;;
  *) fail "로그에 종료의 완료가 없다" ;;
esac

echo "이미지의 확인 통과"
