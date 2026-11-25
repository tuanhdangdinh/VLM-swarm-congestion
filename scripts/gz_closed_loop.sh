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
#   sim | gtlog | nav <robot_id> <x> <y> <yaw> [--map-server] | m4
#   m5 <mock_decision_json> | rec <seconds> | score <goals_json>
#   up <scenario>   start everything in order, waiting for readiness
#   down            stop every process started under <run_dir>
# Each step logs to <run_dir>/<step>[_<robot_id>].log. Mock VLM only.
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
# SC_ROBOTS: "id:x:y:yaw ..." (first robot also runs the map server)
# SC_GOALS: goals JSON for `score`; SC_MAP: map yaml; SC_DECISION: mock decision.
scenario() {
    case "$1" in
    head_on)
        SC_ROBOTS="robot_1:-1.5:0.0:0.0 robot_2:1.5:0.0:3.141592653589793"
        SC_GOALS='{"robot_1": [2.5, 0.0], "robot_2": [-2.5, 0.0]}'
        SC_MAP="$SIM_SRC/maps/warehouse_map_head_on_deadlock.yaml"
        SC_DECISION=config/mock_decisions/head_on_yield.json
        SC_REC_SEC=900
        ;;
    *)
        echo "unknown scenario: $1" >&2
        exit 2
        ;;
    esac
}

step_sim() { exec ros2 launch swarm_simulation gz_head_on_probe.launch.py; }

step_gtlog() {
    exec python3 "$SIM_SRC/scripts/gz_ground_truth_logger.py" log --out "$RUN_DIR/gt.jsonl"
}

step_nav() {
    local rid="$1" x="$2" y="$3" yaw="$4" map_server=false
    [ "${5:-}" = "--map-server" ] && map_server=true
    exec ros2 launch swarm_simulation nav2_robot.launch.py "robot_id:=$rid" \
        "x:=$x" "y:=$y" "yaw:=$yaw" "localization:=$LOCALIZATION" \
        "start_map_server:=$map_server" "map_yaml:=${MAP:?MAP not set}"
}

step_m4() { exec ros2 launch swarm_execution execution.launch.py; }

step_m5() {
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
launch() {
    local name="$1"
    shift
    setsid nohup bash "$0" "$RUN_DIR" "$@" > "$RUN_DIR/$name.log" 2>&1 < /dev/null &
    echo $! >> "$RUN_DIR/pids"
}

wait_for() {
    local desc="$1" timeout="$2"
    shift 2
    local i
    for ((i = 0; i < timeout; i++)); do
        if "$@"; then
            echo "ready: $desc (${i}s)"
            return 0
        fi
        sleep 1
    done
    echo "TIMEOUT waiting for $desc after ${timeout}s" >&2
    return 1
}

clock_up() { timeout 10 ros2 topic list 2>/dev/null | grep -qx /clock; }
# robot_1's log also holds the map server's own lifecycle manager line, so match
# the per-robot navigation manager.
nav_active() {
    grep -q "$1.lifecycle_manager_navigation.*Managed nodes are active" "$RUN_DIR/nav_$1.log" 2>/dev/null
}

step_up() {
    scenario "${1:?scenario}"
    : > "$RUN_DIR/pids"
    echo "$SC_GOALS" > "$RUN_DIR/goals.json"
    launch sim sim
    wait_for "sim /clock" 120 clock_up || exit 1
    launch gtlog gtlog
    local spec rid x y yaw first=1
    local ids=()
    for spec in $SC_ROBOTS; do
        IFS=: read -r rid x y yaw <<< "$spec"
        ids+=("$rid")
        if [ "$first" = 1 ]; then
            MAP="$SC_MAP" launch "nav_$rid" nav "$rid" "$x" "$y" "$yaw" --map-server
            first=0
        else
            MAP="$SC_MAP" launch "nav_$rid" nav "$rid" "$x" "$y" "$yaw"
        fi
    done
    for rid in "${ids[@]}"; do
        wait_for "Nav2 active $rid" 180 nav_active "$rid" || exit 1
    done
    launch rec rec "$SC_REC_SEC"
    launch m4 m4
    sleep 3
    launch m5 m5 "$SC_DECISION"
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
sim) step_sim ;;
gtlog) step_gtlog ;;
nav) step_nav "$@" ;;
m4) step_m4 ;;
m5) step_m5 "$@" ;;
rec) step_rec "$@" ;;
score) step_score "$@" ;;
up) step_up "$@" ;;
down) step_down ;;
*) echo "unknown step: $STEP" >&2; exit 2 ;;
esac
