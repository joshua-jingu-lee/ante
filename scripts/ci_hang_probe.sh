#!/usr/bin/env bash
# 진단용(머지하지 않는다): 명령을 돌리다가 출력이 멈추면 모든 파이썬 프로세스의 스택을 뜬다.
#
# 사용법: scripts/ci_hang_probe.sh <명령> [인자...]
#
# 명령이 스스로 끝나면 그 종료 코드로 끝난다. 출력이 STALE_SECONDS 동안 자라지 않으면
# REDUMP_SECONDS 간격으로 두 번 뜨고, 이 스크립트가 띄운 프로세스만 끝낸 뒤 1로 끝난다.
set -euo pipefail

if [ "$#" -eq 0 ]; then
  echo "사용법: $0 <명령> [인자...]" >&2
  exit 2
fi

stale_seconds=${STALE_SECONDS:-300}
poll_seconds=${POLL_SECONDS:-15}
redump_seconds=${REDUMP_SECONDS:-15}
out_log=${OUT_LOG:-unit-out.log}
dump_file=${DUMP_FILE:-hang-dump.txt}

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
: >"$out_log"
rm -f "$dump_file"
mkfifo "$work/out"
tee "$out_log" <"$work/out" &
tee_pid=$!

# 작업 제어 없이 백그라운드로 띄우면 SIGINT가 무시된 채 상속되어 신호를 쓰는 테스트가 달라진다.
set -m
PYTHONUNBUFFERED=1 "$@" <&0 >"$work/out" 2>&1 &
root=$!
set +m

log_size() { wc -c <"$out_log" | tr -d ' '; }

tree() {
  local child
  echo "$1"
  for child in $(pgrep -P "$1" 2>/dev/null || true); do
    tree "$child"
  done
}

command_of() { ps -o args= -p "$1" 2>/dev/null | tr '\n' ' ' | cut -c1-120; }

spy() {
  command -v py-spy >/dev/null || { echo "(py-spy 없음)"; return 0; }
  sudo -n env "PATH=$PATH" timeout -k 5 45 py-spy dump "$@" 2>&1 ||
    echo "(py-spy 실패: $*)"
}

dump() {
  set +e
  local pid pids="" cmd
  echo "##### HANG DUMP $1 시작 (출력이 ${stale_seconds}초 동안 멈춤) #####"
  date -u
  free -m
  uptime
  ps -eo pid,ppid,nlwp,rss,etime,stat,args --sort=pid | grep -E "python|pytest" | head -40
  for pid in $(tree "$root"); do
    cmd=$(command_of "$pid")
    case "$cmd" in
      *py-spy* | *ci_hang_probe*) ;;
      *python* | *pytest*) pids="$pids $pid" ;;
    esac
  done
  echo "대상 pid:${pids:- 없음}"
  for pid in $pids; do
    echo "=== pid $pid $(command_of "$pid") ==="
    grep -E "Threads|VmRSS|State" "/proc/$pid/status"
    echo "fd: $(ls "/proc/$pid/fd" | wc -l)"
    spy --pid "$pid"
  done
  for pid in $pids; do
    echo "=== native pid $pid $(command_of "$pid") ==="
    spy --native --pid "$pid"
  done
  echo "--- tail $out_log ---"
  tail -5 "$out_log"
  echo
  echo "##### HANG DUMP $1 끝 #####"
  return 0
}

stop_tree() {
  local pid pids
  pids=$(tree "$root")
  for pid in $pids; do kill -TERM "$pid" 2>/dev/null || true; done
  sleep 3
  for pid in $pids; do kill -KILL "$pid" 2>/dev/null || true; done
  kill -KILL -- "-$root" 2>/dev/null || true
}

# 명령의 손자가 파이프를 쥐고 남아도 여기서 멈추지 않는다.
finish_tee() {
  local i
  for i in 1 2 3 4 5; do
    kill -0 "$tee_pid" 2>/dev/null || return 0
    sleep 1
  done
  echo "(명령은 끝났는데 출력 파이프를 쥔 프로세스가 남아 있음)"
  kill -TERM "$tee_pid" 2>/dev/null || true
}

size=0
changed=$SECONDS
checked=$SECONDS
while kill -0 "$root" 2>/dev/null; do
  sleep 1
  [ $((SECONDS - checked)) -ge "$poll_seconds" ] || continue
  checked=$SECONDS
  now=$(log_size)
  if [ "$now" != "$size" ]; then
    size=$now
    changed=$SECONDS
  elif [ $((SECONDS - changed)) -ge "$stale_seconds" ]; then
    dump 1 2>&1 | tee -a "$dump_file" || true
    sleep "$redump_seconds"
    dump 2 2>&1 | tee -a "$dump_file" || true
    stop_tree
    wait "$root" 2>/dev/null || true
    finish_tee
    exit 1
  fi
done

code=0
wait "$root" || code=$?
finish_tee
exit "$code"
