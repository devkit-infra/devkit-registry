#!/usr/bin/env bash
# A new employee's first days, on a machine that has git and Go and nothing else: install devkit
# the way the README says, create an RPC service and an API service in an empty directory, and
# take both to a green pipeline. The templates of this working tree are the ones used. CI runs it
# on every push and once a day; run it before tagging a template version.
#
# What it checks, in the order a developer meets it:
#   1. the installer, `devkit ngs` and `devkit nas` succeed where none of the code generators is
#      installed, and each leaves a service that is generated, compiles and is committed;
#   2. the tools devkit installed are on PATH in the next shell (~/.devkit/env);
#   3. once the IDL has a server: make gen, go build, go vet, make lint and make test pass in both
#      services, and `devkit update --check` finds them up to date, with nothing changed locally;
#   4. the pipeline: a fresh clone of each service, with the IDL at the commit idl.lock names,
#      passes what the generated CI files run (make tools, make gen, go mod tidy, make lint,
#      make test with -race, make build) and no committed file changes on the way;
#   5. the day after: a route added to the gateway's IDL gets its function appended to the handler
#      the template created (by hz, which never touches the rest of that file), and with that
#      function written out the service compiles, lints and passes its tests again;
#   6. a project's first service can be any service: an API service created before any RPC
#      service, and an RPC service created on a machine that joins a project whose IDL already has
#      error codes (errors/). Neither has a go.work beside it or a go.sum yet when its code is
#      generated for the first time, and the generators that come from kit-common have to run so;
#   7. both services start with the configuration they were generated with (on a free port and
#      with registry_disabled, the switch their conf has for running without a Nacos) and stop
#      cleanly on SIGTERM; the gateway answers /ping, the route added in 5 and /docs. The gateway
#      checks logins against a Redis and does not start without one, so its part runs when
#      E2E_REDIS_ADDR names one (host:port, a throwaway one: rate-limit counters are written to
#      it); CI has one, and without it the script says that it skipped this.
#
# Not checked: registration in a real Nacos, the Docker image (test_dockerfile.sh), a second
# method on the RPC service, make vuln (a new advisory must not turn this red).
#
# Nothing of the machine it runs on is used or changed, Go's module and build caches excepted:
# HOME (and with it GOPATH, every generator and ~/.devkit) and the project live in a temporary
# directory.
#
#   scripts/e2e.sh                          the released devkit, installed by install.sh
#   DEVKIT=/path/to/devkit scripts/e2e.sh   another binary, e.g. a build that is not released yet
#   E2E_REDIS_ADDR=127.0.0.1:6399 scripts/e2e.sh   start the gateway too, against this Redis
#   KEEP=1 scripts/e2e.sh                   leave the directory behind for a look
#
# Needs git, go, make, curl and python3, and the network (GitHub and the Go module proxy).
set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd)
installer=https://raw.githubusercontent.com/devkit-infra/devkit/main/install.sh

fail() { echo "FAIL: $*" >&2; exit 1; }
for t in git go make curl python3; do command -v "$t" >/dev/null 2>&1 || fail "$t is needed to run this test"; done
devkit_given=""
if [ -n "${DEVKIT:-}" ]; then
  [ -x "$DEVKIT" ] || fail "DEVKIT=$DEVKIT is not an executable"
  devkit_given=$(cd "$(dirname "$DEVKIT")" && pwd)/$(basename "$DEVKIT")
fi

work=$(mktemp -d)
pid=""
cleanup() {
  [ -z "$pid" ] || kill "$pid" 2>/dev/null || true # a service step 6 started and did not get to stop
  if [ -n "${KEEP:-}" ]; then echo "kept: $work"; return; fi
  chmod -R u+w "$work" 2>/dev/null || true # devkit lock made files read-only
  rm -rf "$work"
}
trap cleanup EXIT

# What Go was told on this machine has to hold under another HOME as well: which toolchain, where
# modules come from, and the two caches (a cold run downloads and compiles for many minutes).
go_dir=$(dirname "$(command -v go)")
export GOTOOLCHAIN="${GOTOOLCHAIN:-$(go env GOTOOLCHAIN)}"
GOPROXY=$(go env GOPROXY) GOSUMDB=$(go env GOSUMDB) GOMODCACHE=$(go env GOMODCACHE) GOCACHE=$(go env GOCACHE)
export GOPROXY GOSUMDB GOMODCACHE GOCACHE

# The new machine. Neither CI nor GOFLAGS of the caller: a pipeline's `CI=true` makes `make gen`
# leave idl.lock alone, which is right in a pipeline and wrong on the developer's machine this is.
export HOME="$work/home"
export PATH="$work/bin:$go_dir:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
unset CI GOFLAGS GOBIN GOPATH ZDOTDIR
export DEVKIT_PLAIN=1 DEVKIT_REGISTRY_DIR="$root"
export MYSQL_TEST_DSN_ROOT="" # the generated tests need no database; none of this machine's is touched
mkdir -p "$HOME" "$work/bin" "$work/shop"
for t in devkit kitex thriftgo hz thrift-gen-validator thrift-gen-http-swagger; do
  if command -v "$t" >/dev/null 2>&1; then
    fail "$t is on PATH ($(command -v "$t")); the test has to start without it, or it cannot tell whether a new machine gets it"
  fi
done

log="$work/step.log"
# step <what> <directory> <shell command>: one line when it works, the output when it does not.
step() {
  local what=$1 dir=$2 cmd=$3 start=$SECONDS code=0
  (cd "$dir" && bash -o pipefail -c "$cmd") > "$log" 2>&1 || code=$?
  if [ "$code" -ne 0 ]; then
    echo "  FAIL  $what"
    echo "        in ${dir#"$work"/}: $cmd   (exit $code)"
    grep -v '^ *go: downloading ' "$log" | tail -80 | sed 's/^/        /'
    exit 1
  fi
  printf '  ok    %-74s %4ss\n' "$what" $((SECONDS - start))
}
commit() { git -C "$1" -c user.name=e2e -c user.email=e2e@example.invalid commit -q -m "$2"; }
clean() { [ -z "$(git -C "$1" status --porcelain)" ] || fail "$2:"$'\n'"$(git -C "$1" status --short)"; }

echo "== a new machine: git, go ($(go env GOVERSION)), no generator; the templates of $root"

# 1. Install, and create the two services with nothing configured.
if [ -n "$devkit_given" ]; then
  cp "$devkit_given" "$work/bin/devkit"
else
  step "install devkit as the README says (install.sh, the latest release)" "$work" "curl -fsSL $installer | INSTALL_DIR='$work/bin' sh"
fi
echo "        $(devkit version | sed -n 1p)$([ -z "$devkit_given" ] || echo " (DEVKIT=$devkit_given)")"

shop="$work/shop"
step "devkit ngs order: an RPC service, nothing configured" "$shop" "devkit ngs order"
# 2. A new shell finds the generators through the file devkit wrote, as the README promises.
[ -f "$HOME/.devkit/env" ] || fail "devkit installed tools and wrote no ~/.devkit/env; that file is what puts them on PATH in the next shell"
# shellcheck disable=SC1091
. "$HOME/.devkit/env"
for t in kitex thriftgo thrift-gen-validator; do
  command -v "$t" >/dev/null 2>&1 || fail "after devkit ngs and with ~/.devkit/env sourced, $t is not on PATH: make gen cannot run in a new shell"
done
step "devkit nas gateway: an API service" "$shop" "devkit nas gateway"
for t in hz thrift-gen-http-swagger; do
  command -v "$t" >/dev/null 2>&1 || fail "after devkit nas, $t is not on PATH: make gen cannot run in a new shell"
done

created() { # created <project directory> <service> <command> <generated path>...
  local dir=$1 svc=$2 cmd=$3 p; shift 3
  for p in "$@"; do
    [ -e "$dir/$svc/$p" ] || fail "$svc/$p is missing after devkit $cmd $svc: the code was not generated"
  done
  [ "$(git -C "$dir/$svc" rev-list --count HEAD 2>/dev/null)" = 1 ] || fail "devkit $cmd $svc did not make the first commit"
  clean "$dir/$svc" "devkit $cmd $svc left files outside its first commit"
  step "$svc: compiles as devkit $cmd left it" "$dir/$svc" "go build ./..."
}
created "$shop" order ngs kitex_gen/order/orderservice go.sum
created "$shop" gateway nas hertz_gen/system router/register.go cmd/gateway/openapi.yaml go.sum
step "devkit ngs news: an RPC service whose name starts with 'new' (thriftgo newsservice_)" "$shop" "devkit ngs news"
created "$shop" news ngs kitex_gen/news/newsservice_ go.sum

# 3. The IDL gets its server, the way the README describes for a project that started without one.
# It also gets its first business code: from then on make gen turns errors/*.thrift into
# kitex_gen/errcode in every service.
mkdir "$shop/idl/errors"
printf '%s\n' '// 通用错误码。' 'namespace go errcode' '' '// 参数错误' 'const i32 BadParam = 1001' > "$shop/idl/errors/common.thrift"
git init -q --bare "$work/idl.git"
git -C "$shop/idl" add -A
commit "$shop/idl" "idl: order, gateway, errors"
git -C "$shop/idl" remote add origin "$work/idl.git"
git -C "$shop/idl" push -q -u origin HEAD
# The server's default branch is the one that was pushed, whatever this git calls the branch of a
# new repository: with another name a clone of the server is an empty directory.
git -C "$work/idl.git" symbolic-ref HEAD "$(git -C "$shop/idl" symbolic-ref HEAD)"
for svc in order gateway news; do
  step "$svc: make gen" "$shop/$svc" "make gen"
  [ "$(cat "$shop/$svc/idl.lock" 2>/dev/null)" = "$(git -C "$shop/idl" rev-parse HEAD)" ] || fail "$svc: make gen did not write the IDL commit into idl.lock"
  grep -q "^self $svc 1\$" "$shop/$svc/idl.deps" 2>/dev/null || fail "$svc: make gen did not write idl.deps (self $svc 1):"$'\n'"$(cat "$shop/$svc/idl.deps" 2>&1)"
  grep -rqs 'BadParam' "$shop/$svc/kitex_gen/errcode" || fail "$svc: make gen did not turn idl/errors/common.thrift into kitex_gen/errcode"
  step "$svc: go build ./... && go vet ./..." "$shop/$svc" "go build ./... && go vet ./..."
  step "$svc: make lint (what the template generates passes the team's rules)" "$shop/$svc" "make lint"
  # make lint runs the devkit the template pins (DevkitVersion); this is the one being tested.
  step "$svc: devkit lint, with this devkit" "$shop/$svc" "devkit lint --idl ../idl"
  step "$svc: make test" "$shop/$svc" "make test"
  git -C "$shop/$svc" add -A
  commit "$shop/$svc" "idl.lock, idl.deps"
done

out=$(cd "$shop" && devkit update --check 2>&1) || fail "devkit update --check:"$'\n'"$out"
for svc in order gateway news; do
  echo "$out" | grep -E "^$svc +[a-z-]+ .*up to date.* none *\$" >/dev/null ||
    fail "devkit update --check must list $svc as up to date with no local changes (a generator that rewrites a managed file shows here):"$'\n'"$out"
done
echo "  ok    devkit update --check: all three up to date, no managed file changed"

# 4. The pipeline, as .github/workflows/ci.yml and .gitlab-ci.yml of the service run it,
#    including GitLab's two-stage build -> test `.idl/` artifact hand-off.
for svc in order gateway; do
  ci="$work/ci/$svc"
  git clone -q "$shop/$svc" "$ci"
  [ -d "$ci/.idl/.git" ] || git clone -q --depth 1 "file://$work/idl.git" "$ci/.idl"
  git -C "$ci/.idl" fetch -q --depth 1 origin "$(cat "$ci/idl.lock")"
  git -C "$ci/.idl" checkout -q "$(cat "$ci/idl.lock")"
  pipeline="env CI=true IDL_DIR=$ci/.idl"
  step "$svc pipeline (build): make tools, make gen, go mod tidy, make build" "$ci" "$pipeline make tools && $pipeline make gen && $pipeline go mod tidy && $pipeline make build"
  [ -x "$ci/bin/$svc" ] || fail "$svc pipeline: make build left no bin/$svc"
  # Simulate the second GitLab job (`test`) receiving `bin/` and `.idl/` artifacts from `build`.
  ci_test="$work/ci/${svc}-test"
  git clone -q "$shop/$svc" "$ci_test"
  cp -R "$ci/bin" "$ci_test/bin"
  cp -R "$ci/.idl" "$ci_test/.idl"
  pipeline_test="env CI=true IDL_DIR=$ci_test/.idl"
  step "$svc pipeline (test with .idl artifact): before_script + make lint + make test" "$ci_test" "[ -d \"$ci_test/.idl/.git\" ] || git clone -q --depth 1 'file://$work/idl.git' \"$ci_test/.idl\"; git -C \"$ci_test/.idl\" fetch -q --depth 1 origin \"\$(cat idl.lock)\" && git -C \"$ci_test/.idl\" checkout -q \"\$(cat idl.lock)\" && $pipeline_test make tools && $pipeline_test make gen && $pipeline_test go mod tidy && $pipeline_test make lint && $pipeline_test make test TESTFLAGS=-race"
  rm -rf "$ci/.idl" "$ci_test/.idl" "$ci_test/bin"
  clean "$ci" "$svc pipeline: a committed file changed or an untracked one appeared (go mod tidy, a generator)"
  clean "$ci_test" "$svc pipeline test stage: a committed file changed or an untracked one appeared"
done

# 5. The day after: one more route in the gateway's system domain.
python3 - "$shop/idl/gateway/system.thrift" <<'PY'
import sys
path = sys.argv[1]
src = open(path, encoding="utf-8").read()
assert src.count("service SystemService {") == 1 and src.rstrip().endswith("}"), "the initial system.thrift is not what this test expects"
src = src.replace("service SystemService {", "struct VersionReq {\n}\n\nstruct Version {\n    1: string version\n}\n\nservice SystemService {")
src = src.rstrip()[:-1].rstrip() + '\n\n    // 版本号。\n    // @public\n    Version GetVersion(1: VersionReq req) (api.get="/v1/system/version")\n}\n'
open(path, "w", encoding="utf-8").write(src)
PY
git -C "$shop/idl" add -A
commit "$shop/idl" "gateway: GetVersion"
git -C "$shop/idl" push -q origin HEAD
handler="$shop/gateway/handler/system/system_service.go"
before=$(grep -c '' "$handler")
step "gateway: make gen after a route was added to the IDL" "$shop/gateway" "make gen"
grep -q '^func GetVersion(ctx context.Context, c \*app.RequestContext) {$' "$handler" || fail "hz did not append GetVersion to $handler"
grep -q '^func Ping(ctx context.Context, c \*app.RequestContext) {$' "$handler" || fail "hz dropped Ping from $handler"
[ "$(head -n "$before" "$handler" | git -C "$shop/gateway" hash-object --stdin)" = "$(git -C "$shop/gateway" rev-parse HEAD:handler/system/system_service.go)" ] ||
  fail "hz changed the part of $handler that was there before; it may only append"
# The appended function is a placeholder (c.BindAndValidate, c.JSON, and no import of consts): the
# guide says to write it out with hertzx, which is what happens here.
python3 - "$handler" <<'PY'
import re, sys
path = sys.argv[1]
src = open(path, encoding="utf-8").read()
new, n = re.subn(r"(?ms)^func GetVersion\(ctx context\.Context, c \*app\.RequestContext\) \{\n.*?^\}\n",
                 "func GetVersion(ctx context.Context, c *app.RequestContext) {\n\tvar req system.VersionReq\n\tif !hertzx.Bind(c, &req) {\n\t\treturn\n\t}\n\thertzx.OK(c, &system.Version{Version: \"e2e\"})\n}\n", src)
assert n == 1, "the function hz appended is not where this test expects it"
open(path, "w", encoding="utf-8").write(new)
PY
step "gateway: go build ./... && go vet ./... with the new route written out" "$shop/gateway" "go build ./... && go vet ./..."
step "gateway: make lint" "$shop/gateway" "make lint"
step "gateway: make test" "$shop/gateway" "make test"

# 6. The first service of a project.
solo="$work/solo"
mkdir "$solo"
step "devkit nas edge: an API service as the first service of a project" "$solo" "devkit nas edge"
created "$solo" edge nas hertz_gen/system router/register.go cmd/edge/openapi.yaml go.sum
# A colleague's machine: the project directory is new, the IDL is the project's and has errors/.
joiner="$work/joiner"
mkdir "$joiner"
printf 'module_prefix: "shop"\nidl_repo: "%s"\n' "$work/idl.git" > "$joiner/devkit.yaml"
step "devkit ngs stock: the first service on a machine, the IDL has error codes" "$joiner" "devkit ngs stock"
[ -f "$joiner/idl/errors/common.thrift" ] || fail "the IDL that machine cloned has no errors/common.thrift: the IDL server of this test is not set up as meant"
created "$joiner" stock ngs kitex_gen/stock/stockservice kitex_gen/errcode go.sum

# 7. They start, and stop when told to.
# start <service> [<VAR=value for its environment>]: runs bin/<service> with its conf/local.yaml,
# in which only two lines change: registry_disabled and the port. Leaves $port and $pid set.
start() {
  local svc=$1 extra=${2:-}
  port=$(python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
  python3 - "$shop/$svc/conf/local.yaml" "$port" <<'PY'
import re, sys
path, port = sys.argv[1], sys.argv[2]
src = open(path, encoding="utf-8").read()
new, a = re.subn(r"(?m)^registry_disabled: false$", "registry_disabled: true", src)
new, b = re.subn(r'(?m)^  addr: "127\.0\.0\.1:\d+"$', '  addr: "127.0.0.1:%s"' % port, new, count=1)
assert a == 1 and b == 1, "conf/local.yaml has no `registry_disabled: false` or no `addr: \"127.0.0.1:<port>\"` under service: any more"
open(path, "w", encoding="utf-8").write(new)
PY
  step "$svc: make build" "$shop/$svc" "make build"
  (cd "$shop/$svc" && exec env $extra ./bin/"$svc") > "$work/$svc.log" 2>&1 &
  pid=$!
  local up="" _
  for _ in $(seq 1 120); do
    kill -0 "$pid" 2>/dev/null || break
    if python3 -c "import socket, sys; s = socket.socket(); s.settimeout(0.2); sys.exit(s.connect_ex(('127.0.0.1', $port)))" 2>/dev/null; then up=1; break; fi
    sleep 0.25
  done
  if [ -z "$up" ]; then
    kill "$pid" 2>/dev/null || true; pid=""
    echo "  FAIL  $svc does not start with the conf it was generated with (registry_disabled: true, port $port):"
    sed 's/^/        /' "$work/$svc.log" | tail -40
    exit 1
  fi
}
stop() { # stop <service>: SIGTERM, and the exit status of a clean stop
  local svc=$1 code=0
  kill -TERM "$pid"
  wait "$pid" || code=$?
  pid=""
  [ "$code" -eq 0 ] || { sed 's/^/        /' "$work/$svc.log" | tail -40; fail "$svc was listening and exited with $code on SIGTERM; a clean stop is 0"; }
}
get() { # get <path> <text the body must contain>: an HTTP 200 from the gateway with that text
  local body
  body=$(curl -fsS --max-time 10 "http://127.0.0.1:$port$1") || { sed 's/^/        /' "$work/gateway.log" | tail -30; fail "gateway: GET $1 did not answer 200"; }
  case "$body" in *"$2"*) ;; *) fail "gateway: GET $1 answered without \"$2\": $body" ;; esac
}

start order
stop order
echo "  ok    order: starts with its generated conf (no Nacos, port $port) and stops cleanly on SIGTERM"

if [ -n "${E2E_REDIS_ADDR:-}" ]; then
  start gateway "REDIS_ADDR=$E2E_REDIS_ADDR"
  get "/ping?message=hi" '"message":"pong: hi"'
  get "/v1/system/version" '"version":"e2e"'
  get "/docs" "<html"
  stop gateway
  echo "  ok    gateway: starts with its generated conf (Redis at $E2E_REDIS_ADDR, port $port), answers /ping, the new route and /docs, stops cleanly"
  gateway="it starts, answers and stops"
else
  echo "  skip  gateway: not started, it needs a Redis for its login check (E2E_REDIS_ADDR=host:port)"
  gateway="NOT started (no E2E_REDIS_ADDR)"
fi

echo "ok: on a new machine devkit creates an RPC service and an API service that generate, compile, lint, test and pass their pipeline; the gateway takes a second route; the RPC service starts and stops; the gateway: $gateway"
