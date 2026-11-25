#!/usr/bin/env bash
# Gazebo Harmonic closed-loop run recipe. Runs INSIDE the vgu-gz-probe:jazzy
# container with the repo mounted at /ws and ros2_ws built with --merge-install:
#
#   docker build -t vgu-gz-probe:jazzy docker/gazebo_probe
#   docker run -d --name vgu_gz --cpus=6 --shm-size=1g -v "$PWD":/ws \
#       vgu-gz-probe:jazzy sleep infinity
#   docker exec vgu_gz bash /ws/scripts/gz_closed_loop.sh /ws/ros2_ws/log/run1 up head_on
#   docker exec vgu_gz bash /ws/scripts/gz_closed_loop.sh /ws/ros2_ws/log/run1 down
#   docker stop vgu_gz && docker rm vgu_gz
#
# Usage: gz_closed_loop.sh <run_dir> <step> [args]
#   sim <scenario> | gtlog <scenario> | nav <robot_id> <x> <y> <yaw> [--map-server]
#   m4 <scenario> | m5 <mock_decision_json> <scenario> | rec <seconds> | score <goals_json>
#   up <scenario>   start everything in order, waiting for readiness
#   down            stop every process started under <run_dir>
# Each step logs to <run_dir>/<step>[_<robot_id>].log. Mock VLM only. If any
# readiness wait in `up` fails, everything `up` started is torn down.
# Overridable env: MAP, LOCALIZATION, FASTRTPS_DEFAULT_PROFILES_FILE, M5_CONFIG.
set -u

RUN_DIR="${1:?usage: gz_closed_loop.sh <run_dir> <step> [args]}"
STEP="${2:?missing step}"
shift 2
mkdir -p "$RUN_DIR"

# The Fast DDS UDP profile is required: shared-memory transport silently drops
# data between processes here.
set +u
source /opt/ros/jazzy/setup.bash
source /ws/ros2_ws/install/setup.bash
set -u
export FASTRTPS_DEFAULT_PROFILES_FILE="${FASTRTPS_DEFAULT_PROFILES_FILE:-/ws/config/dds/fastdds.xml}"
export PYTHONPATH="/ws:${PYTHONPATH:-}"
cd /ws

SIM_SRC=/ws/ros2_ws/src/swarm_simulation
LOCALIZATION="${LOCALIZATION:-static}"
M5_CONFIG="${M5_CONFIG:-$SIM_SRC/config/gz_orchestrator_mock.yaml}"

# Scenario table. To add a scenario, add a case arm setting these variables.
# SC_ROBOTS: "id:x:y:yaw ..." (first robot also runs the map server); the
# poses must match the world's spawn poses, since they set Nav2's static
# map -> <id>/odom and the spawn-relative odom relay in `sim`.
# SC_WORLD: world name (worlds/<name>.sdf, /world/<name>/... topics).
# SC_GOALS: goals JSON for `score`; SC_MAP: map yaml; SC_DECISION: mock decision.
# SC_CLOSED_LOOP: 1 only when M5 has a matching config (M5_CONFIG); 0 scenarios
# are RTF-only, so `up` stops after Nav2 and m4/m5 refuse to start.
scenario() {
    case "$1" in
    head_on)
        SC_WORLD=head_on_probe
        SC_ROBOTS="robot_1:-1.5:0.0:0.0 robot_2:1.5:0.0:3.141592653589793"
        SC_GOALS='{"robot_1": [2.5, 0.0], "robot_2": [-2.5, 0.0]}'
        SC_MAP="$SIM_SRC/maps/warehouse_map_head_on_deadlock.yaml"
        SC_DECISION=config/mock_decisions/head_on_yield.json
        SC_REC_SEC=900
        SC_CLOSED_LOOP=1
        ;;
    intersection)
        SC_WORLD=intersection_probe
        SC_ROBOTS="robot_1:-1.75:0.0:0.0 robot_2:1.75:0.0:3.141592653589793 robot_3:0.0:-1.75:1.5707963267948966 robot_4:0.0:1.75:-1.5707963267948966"
        SC_GOALS='{"robot_1": [1.75, 0.0], "robot_2": [-1.75, 0.0], "robot_3": [0.0, 1.75], "robot_4": [0.0, -1.75]}'
        SC_MAP="$SIM_SRC/maps/warehouse_map_intersection_bottleneck.yaml"
        SC_DECISION=config/mock_decisions/intersection_yield_once.json
        SC_REC_SEC=900
        SC_CLOSED_LOOP=0
        ;;
    *)
        echo "unknown scenario: $1" >&2
        exit 2
        ;;
    esac
    local spec rid x y yaw
    SC_IDS="" SC_SPAWNS=""
    for spec in $SC_ROBOTS; do
        IFS=: read -r rid x y yaw <<< "$spec"
        SC_IDS="${SC_IDS:+$SC_IDS,}$rid"
        SC_SPAWNS="${SC_SPAWNS:+$SC_SPAWNS;}$x,$y,$yaw"
    done
}

step_sim() {
    scenario "${1:?scenario}"
    exec ros2 launch swarm_simulation gz_head_on_probe.launch.py \
        "world:=$(ros2 pkg prefix swarm_simulation)/share/swarm_simulation/worlds/$SC_WORLD.sdf" \
        "robot_ids:=$SC_IDS" "spawns:=$SC_SPAWNS" "expected_robot_ids:=$SC_IDS"
}

step_gtlog() {
    scenario "${1:?scenario}"
    exec python3 "$SIM_SRC/scripts/gz_ground_truth_logger.py" log --out "$RUN_DIR/gt.jsonl" \
        --topic "/world/$SC_WORLD/dynamic_pose/info" --robots "$SC_IDS"
}

step_nav() {
    local rid="$1" x="$2" y="$3" yaw="$4" map_server=false
    [ "${5:-}" = "--map-server" ] && map_server=true
    exec ros2 launch swarm_simulation nav2_robot.launch.py "robot_id:=$rid" \
        "x:=$x" "y:=$y" "yaw:=$yaw" "localization:=$LOCALIZATION" \
        "start_map_server:=$map_server" "map_yaml:=${MAP:?MAP not set}"
}

require_closed_loop() {
    if [ "$SC_CLOSED_LOOP" != 1 ]; then
        echo "scenario $1 is RTF-only: no M5 config yet, refusing to start m4/m5" >&2
        exit 2
    fi
}

step_m4() {
    scenario "${1:?scenario}"
    require_closed_loop "$1"
    exec ros2 launch swarm_execution execution.launch.py
}

step_m5() {
    scenario "${2:?scenario}"
    require_closed_loop "$2"
    VGU_MOCK_DECISION_FILE="${1:?mock decision json}" exec ros2 run swarm_orchestrator \
        orchestrator_node --ros-args -p "config_file:=$M5_CONFIG"
}

step_rec() {
    exec python3 "$SIM_SRC/scripts/gz_record_scene_state.py" "${1:?seconds}" "$RUN_DIR/perception.jsonl"
}

step_score() {
    local goals="${1:?goals_json}" cfg="$RUN_DIR/goals_config.yaml"
    python3 - "$goals" "$cfg" <<'PY'
import json, sys, yaml
goals = json.loads(sys.argv[1])
tasks = {rid: {"goal": g} for rid, g in goals.items()}
with open(sys.argv[2], "w") as f:
    yaml.safe_dump({"initial_tasks": tasks}, f)
PY
    python3 "$SIM_SRC/scripts/gz_ground_truth_logger.py" score \
        --log "$RUN_DIR/gt.jsonl" --config "$cfg" | tee "$RUN_DIR/score.json"
}

# Start a step detached from this shell, logging to <run_dir>/<name>.log.
# LAST_PID is the step's process (also its process-group leader).
launch() {
    local name="$1"
    shift
    setsid nohup bash "$0" "$RUN_DIR" "$@" > "$RUN_DIR/$name.log" 2>&1 < /dev/null &
    LAST_PID=$!
    echo "$LAST_PID" >> "$RUN_DIR/pids"
}

# A dead child stays a zombie until bash reaps it, and kill -0 succeeds on a
# zombie, so check the process state instead.
alive() { [ -r "/proc/$1/status" ] && ! grep -q '^State:[[:space:]]*Z' "/proc/$1/status"; }

# wait_for <desc> <timeout_s> <watched_pid> <cmd...>: poll cmd once a second;
# give up early if the watched step's process has died.
wait_for() {
    local desc="$1" timeout="$2" pid="$3"
    shift 3
    local i
    for ((i = 0; i < timeout; i++)); do
        if "$@"; then
            echo "ready: $desc (${i}s)"
            return 0
        fi
        if ! alive "$pid"; then
            echo "FAILED waiting for $desc: process $pid exited after ${i}s" >&2
            return 1
        fi
        sleep 1
    done
    echo "TIMEOUT waiting for $desc after ${timeout}s" >&2
    return 1
}

# Tear down everything `up` started, then fail.
abort_up() {
    echo "up: aborting, stopping started steps" >&2
    step_down
    exit 1
}

# --no-daemon: a ros2 daemon left over from an earlier sim still lists /clock.
clock_up() { timeout 10 ros2 topic list --no-daemon 2>/dev/null | grep -qx /clock; }
# robot_1's log also holds the map server's own lifecycle manager line, so match
# the per-robot navigation manager.
nav_active() {
    grep -q "$1.lifecycle_manager_navigation.*Managed nodes are active" "$RUN_DIR/nav_$1.log" 2>/dev/null
}
# M5 needs all three M4 nodes; each logs one startup line once its
# subscriptions exist.
m4_ready() {
    local f="$RUN_DIR/m4.log"
    grep -q "Command bus started" "$f" 2>/dev/null &&
        grep -q "Coordination client started" "$f" 2>/dev/null &&
        grep -q "Safety monitor started" "$f" 2>/dev/null
}

step_up() {
    scenario "${1:?scenario}"
    : > "$RUN_DIR/pids"
    echo "$SC_GOALS" > "$RUN_DIR/goals.json"
    launch sim sim "$1"
    wait_for "sim /clock" 120 "$LAST_PID" clock_up || abort_up
    launch gtlog gtlog "$1"
    local spec rid x y yaw first=1
    local ids=() nav_pids=()
    for spec in $SC_ROBOTS; do
        IFS=: read -r rid x y yaw <<< "$spec"
        ids+=("$rid")
        if [ "$first" = 1 ]; then
            MAP="$SC_MAP" launch "nav_$rid" nav "$rid" "$x" "$y" "$yaw" --map-server
            first=0
        else
            MAP="$SC_MAP" launch "nav_$rid" nav "$rid" "$x" "$y" "$yaw"
        fi
        nav_pids+=("$LAST_PID")
    done
    local i
    for i in "${!ids[@]}"; do
        wait_for "Nav2 active ${ids[$i]}" 180 "${nav_pids[$i]}" nav_active "${ids[$i]}" || abort_up
    done
    if grep -q "event=spawn_mismatch" "$RUN_DIR/sim.log" 2>/dev/null; then
        echo "up: spawn_mismatch in sim.log, world and scenario table disagree" >&2
        abort_up
    fi
    if [ "$SC_CLOSED_LOOP" != 1 ]; then
        echo "up: $1 is an RTF-only scenario with no M5 config yet; m4/m5 not started; logs in $RUN_DIR"
        return 0
    fi
    launch rec rec "$SC_REC_SEC"
    launch m4 m4 "$1"
    wait_for "M4 nodes started" 60 "$LAST_PID" m4_ready || abort_up
    launch m5 m5 "$SC_DECISION" "$1"
    echo "up: $1 started; logs in $RUN_DIR"
}

step_down() {
    [ -f "$RUN_DIR/pids" ] || return 0
    local pid
    while read -r pid; do
        kill -INT -- "-$pid" 2>/dev/null || kill -INT "$pid" 2>/dev/null
    done < "$RUN_DIR/pids"
    sleep 5
    while read -r pid; do
        kill -KILL -- "-$pid" 2>/dev/null
    done < "$RUN_DIR/pids"
    pkill -f "gz sim" 2>/dev/null
    pkill -f "gz topic" 2>/dev/null
    return 0
}

case "$STEP" in
sim) step_sim "$@" ;;
gtlog) step_gtlog "$@" ;;
nav) step_nav "$@" ;;
m4) step_m4 "$@" ;;
m5) step_m5 "$@" ;;
rec) step_rec "$@" ;;
score) step_score "$@" ;;
up) step_up "$@" ;;
down) step_down ;;
*) echo "unknown step: $STEP" >&2; exit 2 ;;
esac
