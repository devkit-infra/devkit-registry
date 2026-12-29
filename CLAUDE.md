# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

The template registry consumed by the `devkit` CLI (sibling checkout at
`../devkit`). There is no build here: the repo is data. Format and rules are
authoritative in `../devkit/docs/registry.md`; read that before editing.
There are two components, both whole-project templates: `kitex-service`
behind `devkit ngs` (RPC) and `hertz-service` behind `devkit nas` (HTTP API) (the early `logger` and `grpc` components were removed; shared
code lives in the Go module `github.com/devkit-infra/devkit-common`, checked out
locally at `../devkit-common`).

## Layout and contract

- `registry.json` on `main` lists the *latest* version of every component. It
  is what `devkit ngs` installs and what `devkit update --check` compares with.
- `components/<name>/component.json` declares name, version, vars, hooks, once.
- `components/<name>/files/**` is written into the new service keeping relative
  paths. Path segments may contain `{{.Var}}`; only files ending in `.tmpl`
  are rendered (suffix dropped), everything else is copied byte for byte.
- `components/<name>/idl/**` is written by ngs into `<project>/idl/` (the IDL
  repository checkout), never over an existing file.
- Every published version is an immutable git tag `<name>/v<version>`.
  devkit downloads by tag and caches forever, so never retag or force-push a
  tag once pushed; publish a new version instead.

## Publishing a change

1. Edit files, bump `version` in `component.json`, add its changelog entry.
2. Set the same version in `registry.json`.
3. Commit, and push the commit to a branch (`git push origin HEAD:refs/heads/next`): the `check`
   workflow runs on every branch (check.py, the image test, `scripts/e2e.sh`).
4. `scripts/publish.sh`. It waits for that run and, once it is green, moves main to the commit
   and pushes the tags `<name>/v<version>` of the versions that are new, in one atomic push.
   `--dry-run` says what it would push.

Version strings carry no leading `v` in JSON; the `v` is only in the tag.

Do not tag or push main by hand. `publish.sh` refuses what cannot be taken back: a working tree
with uncommitted changes, a HEAD that does not contain origin/main, a component whose files
changed while its version did not, a failing check.py, and a commit whose CI is red or never ran.
main and the tags go out together because of what lies between them otherwise: `registry.json`
on main is read by the next `devkit ngs` / `devkit update` of everybody, and a version named
there whose tag does not exist yet is a 404 for all of them. A commit that changes no template
(documentation, CI) is published the same way; then only main moves. The script is tested
against a scratch origin and a fake `gh`; the cases are in its commit message.

`DevkitVersion` must be at least the newest devkit tag that changed the
built-in skills (`../devkit/internal/skills/builtin`): devkit update and pull
compare the binary with it before refreshing the skill copies. check.py
fails otherwise; CI runs it on every push and daily, and devkit's release
workflow runs it after each tag.

After pushing, the new index is not visible immediately: raw.githubusercontent.com
caches `registry.json` for 300 s, separately per `Accept-Encoding`. Plain
`curl` may already show the new version while devkit (Go client, gzip) still
gets the old one. Check with `curl --compressed` and wait before concluding a
publish went wrong.

Test hygiene: commit real edits before mutating template files for an
upgrade test, and clean up with `git stash`/a scratch copy, never with
`git checkout --` on files that also carry uncommitted work.

## Testing a template before tagging

```sh
scripts/e2e.sh                            # what CI's e2e job runs; about three minutes with warm Go caches
DEVKIT=../devkit/bin/devkit scripts/e2e.sh   # with a devkit that is not released yet
KEEP=1 scripts/e2e.sh                     # leave the generated project behind for a look
scripts/test_dockerfile.sh                # the image of both templates (needs docker)
```

`scripts/e2e.sh` is a new employee's first days on a machine that has git and Go and nothing else,
with the templates of the working tree: install devkit as the README says, `devkit ngs order` and
`devkit nas gateway` with nothing configured, then for both services make gen, build, vet, make
lint, make test, `devkit update --check`, the pipeline on a fresh clone (what the generated CI
files run, with `CI=true` and the IDL at the commit of idl.lock), and a second route added to the
gateway's IDL, and both services started with the conf they were generated with and stopped
again. HOME (and with it GOPATH and `~/.devkit`) is a temporary directory; only Go's module
and build caches are shared with the machine. Its header lists what it does not check
(registration in a real Nacos, a second RPC method, make vuln). The gateway is started only when
`E2E_REDIS_ADDR=host:port` names a Redis, a throwaway one (`docker run --rm -d -p
127.0.0.1:6399:6379 valkey/valkey:8`); CI has a `valkey` service for it.

It starts on a machine without any generator on purpose. Until 2026-12-24 the check before a tag
was a person running `devkit ngs` on a machine that had run `make tools` long ago, and from the day
the templates began to need a thriftgo plugin (hertz-service 0.15.0, kitex-service 0.34.0, October
7th and 8th) `devkit ngs` failed on a new machine and `devkit nas` reported a service it had not
generated: devkit installs kitex, thriftgo and hz, the plugins come from `make tools`, and nothing
ran `make tools` for a new service. The `post_install` hook does now (`make tools && make gen &&
go mod tidy`). What a template needs is the template's to say, in its `tools` target; `make gen`'s
`check-tools` names a missing plugin with "Run: make tools".

The script also creates "the first service of a project" twice, an API service before any RPC
service and an RPC service on a machine that joins a project whose IDL has `errors/`: in both the
tools that come from kit-common (`cmd/apidoc`, `cmd/errgen`) run where there is neither a go.work
nor a go.sum yet, which is why the Makefiles call them as `GOWORK=off go run -mod=mod ...`. A plain
`go run <kit-common package>` works only once one of the two files exists; `devkit nas` in a new
project failed on it until 0.70.25, found by the live check after a release, not by the script,
which always ran `ngs` first. When a template gains a `go run` of a module package, keep that form.

To try one step by hand, the old recipe still works:

```sh
export DEVKIT_REGISTRY_DIR=$PWD          # devkit reads the working tree, ignores tags
export HOME=$(mktemp -d)                 # keep your real ~/.devkit untouched
mkdir /tmp/proj && cd /tmp/proj && devkit ngs order
```

`devkit-common` is public, so `go mod tidy` in the generated service resolves
through proxy.golang.org. Only when testing an *unpublished* version of the
common module do you need the file-based module proxy described in
`../devkit/CLAUDE.md`.

## hertz-service specifics

- The HTTP API is Thrift IDL with Hertz annotations (`api.get="/ping"`), generated with `hz`.
  Verified with hz v0.9.7 / Hertz v0.10.6: never run `hz new`. The template ships `.hz`
  (`handlerDir: handler`, `modelDir: hertz_gen`, `routerDir: router`; `hz update` has no
  `--router_dir` flag, it reads this file) and the Makefile runs only
  `hz update -I $(IDL_DIR) -idl ... -t template=slim`. `template=slim` makes plain structs;
  without it the models need `replace github.com/apache/thrift => v0.13.0` in go.mod.
- Generated and git-ignored like `kitex_gen/`: `hertz_gen/`, `router/**/*.go` except
  `router/**/middleware.go`. hz creates `handler/<ns>/<service>.go` and `middleware.go` once and
  afterwards only appends (a stub per new method); the template pre-creates the handler with a
  working `Ping`, at the path hz expects (`handler/{{.Service | snake}}/{{.Service | snake}}_service.go`).
  That file must import `hertz_gen/<ns>` under the package's own name, never an alias: hz appends
  stubs that say `<ns>.XxxReq` and does not touch the imports of an existing file (0.1.0 used the
  alias `api` and the first added route did not compile; found by doing the new-employee
  walkthrough for real). When a template pre-creates a file a generator later appends to, run the
  generator once more with a changed IDL before releasing.
- A Hertz handler imports `github.com/cloudwego/hertz/pkg/app`, so the service's own `app` package
  cannot be used from handlers. What handlers need (RPC clients, Redis) lives in package `deps`
  (`deps/deps.go`, a `once` file); `app.Setup(cfg, h)` creates it. Do not move it back into `app`.
- `main.go`: `config.LoadDefault` -> `kitexx.NewRuntime` -> `hertzx.New(rt)` -> `hertzx.SetSpec`
  (the OpenAPI document `make gen` embeds) -> `hertzx.RequireLogin` when `auth.enabled` ->
  `app.Setup(&cfg, rt, h)` -> `router.GeneratedRegister(h)` -> `hertzx.ServeDocs` ->
  `hertzx.Run`; before that, `--list-jobs`, `--job` and `--verify` as in the RPC template. The configuration is `kitexx.Config`
  (`hertzx.Config` is an alias), so `conf/*` are the RPC template's with HTTP wording; keep the
  two sets in step when a setting is added.
- A gateway is generated with `auth.enabled: true` and, because the login check reads the
  sessions from Redis, with `redis.enabled: true` (local: 127.0.0.1:6379, static; dev, uat, prod:
  `source: platform`). Until 0.70.24 Redis was off in the generated conf, the two settings
  contradicted each other, and a new gateway refused to start (`authx: the verifier needs Redis`)
  until somebody switched it on by hand, as every gateway in use had. Keep the two in step; e2e.sh
  starts the generated gateway and calls it.
- Both templates must pin the same `CommonVersion`, `KitexVersion`, `ThriftgoVersion`, `GoVersion`
  (a project has one `kit-common/` and one set of generators); `scripts/check.py` fails otherwise, and
  also checks `HertzVersion` against the pinned common's go.mod and the `post_update` literal.
  A common release therefore means a new version of BOTH templates.

## kitex-service specifics

- `Module` is passed by ngs with `--set` semantics (there is no go.mod to read
  yet). `go.mod`, `idl.mk`, `app/*`, `conf/*.yaml`, `handler/*`, `repo/*`, `README.md` are `once`
  files: created, then owned by the developer (`idl.lock` and `idl.deps` are in the list too:
  `make gen` writes them and `devkit update` must leave them alone). Infra files (Makefile,
  the CI files, Dockerfile, `cmd/<svc>/main.go`) stay managed so
  they can be upgraded with `devkit update`.
- User data never lives in a managed file. The list of IDLs to generate is in
  `idl.mk` (a `once` file, `IDLS := ...`), which the managed `Makefile` pulls
  in with `-include idl.mk` and a `?=` fallback. Before 0.2.1 the list was a
  line in the Makefile, so any service calling another one had a "modified"
  Makefile that `devkit update` could no longer upgrade.
- The Makefile generates from `IDL_DIR ?= ../idl`; `kitex_gen/` is git-ignored
  and CI regenerates it after checking out the IDL project.
- Two CI files, both wrapped in `{{if}}` on the `CI` var (`github`, `gitlab`,
  `both`, `none`): `.github/workflows/ci.yml` and `.gitlab-ci.yml`. A template
  that renders empty produces no file (devkit >= 0.1.3), so exactly the wanted
  ones appear. ngs sets `CI` from the host of `module_prefix`/`idl_repo` and
  `IdlRepo` to the IDL project *path*; when `IdlRepo` is empty the GitHub file
  falls back to `<repository_owner>/idl` and the GitLab file to
  `${CI_PROJECT_NAMESPACE}/idl`. The GitLab pipeline clones IDL with
  `CI_JOB_TOKEN`, which the IDL project must allow (job token permissions).
  It runs for real in the projects: sportsbook's shared pipeline includes the
  generated file for its build and test stages and adds package and deploy.
- `main.go` imports `kitex_gen/...`, so the service only compiles after
  `make gen`; the post_install hook runs it (ngs installs kitex/thriftgo first).
- Kitex package naming used in templates: namespace `{{.Service | snake}}`,
  service package `{{.Service | title | lower}}service`
  (`order-item` -> `order_item/orderitemservice`). One exception that `main.go.tmpl` mirrors with
  template built-ins (`slice`, `eq`; no devkit function, so older CLIs still render it): thriftgo
  appends `_` to a Thrift service whose name begins with `New` (`news` -> `news/newsservice_`,
  interface `NewsService_`), because of the `NewXxx` constructors it generates. Do not name a
  test service `new...` and expect the plain name. `main.go` has no helper around `zlog.Fatal`:
  called in place, the record's caller is the step that failed.
- `main.go` is managed and uses the common library's API, while `go.mod` is a
  `once` file and `devkit update` reuses the vars stored at creation time
  (including the then-default `CommonVersion`). So when a template version
  needs a newer common, the `post_update` hook must name that version
  literally (`go get ...devkit-common@vX.Y.Z && go mod tidy`): with a devkit
  older than 0.1.8, `{{.CommonVersion}}` still resolves to the value stored at
  creation and would re-pin existing services to the old one.
- Defaults `CommonModule`/`CommonVersion`/`KitexVersion` must stay in sync
  with `../devkit-common` (module `github.com/devkit-infra/devkit-common`, its go.mod
  kitex version and latest tag). Releasing a new common version therefore
  means a new `kitex-service` version here too. `IdlRepo` and
  `GoPrivate` are filled by ngs from the project's devkit.yaml; the CI
  template uses `{{"{{"}}` escapes to emit literal GitHub `${{ }}` syntax.

## One version for the whole team

The owner's rule: every service uses the same Kitex, thriftgo and common
version, and nobody can choose otherwise. The template is the single source:

- `GoVersion`, `KitexVersion`, `ThriftgoVersion`, `CommonVersion`, `CommonModule`,
  `DevkitVersion`, the plugins' `ValidatorVersion` / `SwaggerGenVersion`, and in the API template
  `HertzVersion` and `HzVersion` are
  `"track": true`. devkit (>= 0.1.9) always renders them from the newest
  template, on creation and on update, and refuses `--set` / `devkit.yaml`
  `vars:` for them. Do not add an escape hatch.
- Kitex appears in three places that must agree: the `KitexVersion` default,
  the literal in the `post_update` hook, and the `go.mod` of the pinned
  `devkit-common` release. **To raise Kitex: first release a common version on
  the new Kitex, then set `KitexVersion`, `CommonVersion` and both literals in
  the hook here, in one commit.** `scripts/check.py` enforces all of this and
  runs in CI (`.github/workflows/check.yml`); run it before tagging.
- The hook names versions literally because a devkit older than 0.1.8 would
  expand `{{.KitexVersion}}` to the value stored when the service was created
  and downgrade it.
- `go.mod` is a `once` file, so the hook (`go get kitex@… common@…`) is what
  moves existing services; the Makefile's `check-tools` stops `make gen` when
  the installed generators are not the team's versions.

## Known vulnerabilities and the Go patch level (kitex-service 0.78.21 / hertz-service 0.70.22)

- `make vuln` (managed Makefile) runs `govulncheck` with `GOWORK=off`, and both CI files run it after
  the tests. It is deliberately **not** part of `make lint`: the owner decided (2026-12-18) that lint
  and the pre-push hook stay fast and work offline, and that a newly published advisory must not stop
  every push of everybody at once. Do not fold it into lint.
- The GitHub workflow installs `go-version: "{{.GoVersion}}"` with `check-latest: true`. Before, it
  used `go-version-file: go.mod`, which for `go 1.26.0` installs exactly 1.26.0: CI built and tested
  with a standard library many patch releases old, and `make vuln` would have reported nothing but
  that. The GitLab file uses the image `golang:{{.GoVersion}}`, which is the newest patch already.
- `govulncheck@latest` is not pinned: the tool and its database are only useful current.
- A finding in a dependency that comes with kit-common is fixed in devkit-common (its CI has the
  same check) and reaches services with the next template version; a service may raise the module
  in its own go.mod in the meantime.

## Framework files versus service files

The owner's rule: the framework is maintained centrally through devkit, so
nothing specific to one service may live in a framework file. A managed file
that developers are told to edit becomes "modified" and can never be updated
again. This went wrong twice (the `IDLS` line in the Makefile, then `Config`
and `OnShutdown` in `main.go`) and was fixed the same way both times: move the
service's part into a `once` file that the managed file calls or includes.

- Managed (framework): `cmd/<svc>/main.go`, `Makefile`, CI files,
  `Dockerfile`, `.dockerignore`, `.gitignore`, `conf/README.md` and `conf/README.zh-CN.md`, and in
  an API service `.hz`. Never tell anyone to edit these.
- `once` (service): `app/*`, `handler/*`, `repo/*` (RPC) or `deps/*` (API), `conf/*.yaml`,
  `idl.mk`, `go.mod`, `README.md`.
- `main.go` only sequences the start-up and calls into `app`: `app.Setup(&cfg, rt)` and
  `app.ServerOptions(&cfg)` (`app.Setup(&cfg, rt, h)` in an API service), `app.Jobs(rt)` for the
  scheduled jobs and `app.Checks(&cfg, rt)` for `--verify`. When a service needs a new kind of hook, add a
  function to the `app/app.go` template and call it from `main.go`; do not
  document "edit main.go". Existing services get new `app` functions only if
  `main.go` tolerates their absence, so a new required hook is a breaking
  change that needs a changelog action.

## Telling developers what changed

`conf/*.yaml`, `handler/*`, `go.mod`, `idl.mk` are `once` files, so an update
can never put a new setting into them. Two things compensate, and both must be
maintained with every template change:

- `changelog` in `component.json`: one entry per version with `changes` (what
  is different) and `action` (what the developer may want to do by hand, with
  the exact snippet). `devkit update` (>= 0.1.6) prints the entries between the
  installed and the new version. An entry with no `action` is fine; a new
  config setting without an `action` is a bug.
- `conf/README.md` and `conf/README.zh-CN.md`: a managed reference of every setting with its
  default, one file per language. It is excluded from `once` because the pattern is `conf/*.yaml`.

Comments in `conf/local.yaml` / `conf/dev.yaml` / `conf/uat.yaml` / `conf/prod.yaml` are bilingual and
explain every key. The owner could not read them while the languages ran into each other, so the
layout is a rule and `scripts/check.py` enforces it: the English block, an empty comment line, then
the Chinese block; never both languages on one line (a short `English / 中文` label is the one
exception); a file header is the whole English part, a `# ----` divider, the whole Chinese part.
Markdown is never bilingual in one file: `conf/README.md` (English) and `conf/README.zh-CN.md`
(Chinese) have the same structure and a language switch in the first lines; change both together.

## Gotchas

- No project's name in a template, comments included: the examples say `shop` (the README's
  project). Until 0.78.23 / 0.70.24 the commented S3 buckets and namespaces were sportsbook's.
- No deployment manifests among a service's files either. 0.79.0 / 0.71.0 were first written with
  `deploy/argocd-migrate-job.yaml` and `deploy/helm-migrate-job.yaml` as managed files in every
  service; the owner had them taken out before the release (2026-12-29): how a project deploys is
  the project's, in its infra repository. What the framework can say is the shape of the Job that
  runs `--migrate`, and it says it in `conf/README.md`.
- `components/<name>/idl-ci/` is what `devkit ngs` / `nas` write into a *new* IDL repository (the
  compatibility pipelines and `retired-fields.json`), from the template of the project's first
  service. Both templates carry the same files and `scripts/check.py` fails when they differ.
  The pipelines name the devkit they run and are never rewritten; devkit's lint rule
  `idl-ci-version` tells a project when to raise it.
- Templates run with `missingkey=error`: an undefined `{{.Foo}}` breaks the
  install. Built-ins are `Module`, `Project`, `ComponentName`,
  `ComponentVersion` plus the component's declared `vars`.
- Hooks are rendered as templates and run with `sh -c` in the service directory.
