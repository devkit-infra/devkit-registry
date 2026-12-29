#!/usr/bin/env python3
"""Tests the optional delivery pipeline of both service templates.

Renders the templates with Go, checks the GitLab pipeline, runs the delivery
helper with Helm, and exercises deployment against fake Helm, Git and Argo CD.
No GitLab, Kubernetes or Argo CD server is contacted.

    python3 scripts/test_delivery.py

Needs Go, Helm 3 and PyYAML.
"""
import base64
import http.server
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest

import yaml

ROOT = Path(__file__).resolve().parent.parent
COMPONENTS = ("kitex-service", "hertz-service")

BATCH = r'''
package main
import (
 "bytes"
 "encoding/json"
 "os"
 "text/template"
)
type input struct {
 Files map[string]string
 Data map[string]any
}
func main() {
 var in input
 if err := json.NewDecoder(os.Stdin).Decode(&in); err != nil { panic(err) }
 out := map[string]string{}
 for name, text := range in.Files {
   t, err := template.New(name).Option("missingkey=error").Parse(text)
   if err != nil { panic(name + ": " + err.Error()) }
   var b bytes.Buffer
   if err := t.Execute(&b, in.Data); err != nil { panic(name + ": " + err.Error()) }
   out[name] = b.String()
 }
 if err := json.NewEncoder(os.Stdout).Encode(out); err != nil { panic(err) }
}
'''


def sh(args, cwd=None, env=None, check=True, input=None):
    r = subprocess.run(args, cwd=cwd, env=env, input=input, text=True,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and r.returncode:
        raise AssertionError(f"{args} failed ({r.returncode})\n{r.stdout}\n{r.stderr}")
    return r


class DeliveryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for tool in ("go", "helm", "git", "openssl"):
            if not shutil.which(tool):
                raise RuntimeError(f"{tool} is required")
        cls.tmp = tempfile.TemporaryDirectory(prefix="devkit-delivery-")
        cls.work = Path(cls.tmp.name)
        renderer = cls.work / "render.go"
        renderer.write_text(BATCH)
        cls.renderer = cls.work / "render"
        env = dict(os.environ, GOWORK="off", GO111MODULE="off")
        sh(["go", "build", "-o", str(cls.renderer), str(renderer)], cwd=cls.work, env=env)
        helper = cls.work / "helper"
        helper.mkdir()
        shutil.copy(ROOT / "components/kitex-service/files/scripts/delivery.go", helper / "delivery.go")
        cls.helper = cls.work / "delivery"
        sh(["go", "build", "-o", str(cls.helper), str(helper / "delivery.go")], cwd=helper, env=env)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def render(self, component, ci="gitlab", service="order"):
        comp = ROOT / "components" / component
        meta = json.loads((comp / "component.json").read_text())
        data = {v["name"]: v.get("default", "") for v in meta["vars"]}
        data.update(Service=service, Module="example.com/" + service, Project=service,
                    ComponentName=component, ComponentVersion=meta["version"], CI=ci)
        files = {}
        base = comp / "files"
        for p in base.rglob("*"):
            if not p.is_file():
                continue
            rel = p.relative_to(base).as_posix()
            if rel == ".gitlab-ci.yml.tmpl" or rel.startswith("deploy/") or rel == "scripts/delivery.go":
                files[rel] = p.read_text()
        templ = {k: v for k, v in files.items() if k.endswith(".tmpl")}
        rendered = json.loads(sh([str(self.renderer)], input=json.dumps({"Files": templ, "Data": data})).stdout)
        dest = Path(tempfile.mkdtemp(dir=self.work))
        for rel, content in files.items():
            if rel.endswith(".tmpl"):
                content = rendered[rel]
                rel = rel[:-5]
                if not content.strip():
                    continue
            out = dest / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(content)
        return dest

    def setup_service(self, component="kitex-service", service="order", jobs=None):
        d = self.render(component, service=service)
        out = d / "output/delivery"
        out.mkdir(parents=True)
        if jobs is None:
            jobs = [
                {"name": "permission-audit", "schedule": "0 2 * * *", "timeout_seconds": 300},
                {"name": "ledger-reconcile", "schedule": "30 2 * * *", "timeout_seconds": 600},
            ]
        (out / "jobs.json").write_text(json.dumps({"jobs": jobs}))
        (out / "image.json").write_text(json.dumps({
            "repository": "registry.example.com/shop/" + service,
            "tag": "a" * 40 + "-12",
            "digest": "sha256:" + "b" * 64,
        }))
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("DELIVERY_", "ARGOCD_", "CI_"))}
        env.update(DELIVERY_SERVICE=service, CI_COMMIT_SHA="a" * 40, CI_PIPELINE_ID="12",
                   DELIVERY_ENV="prod")
        return d, env

    def helper_run(self, d, env, command, check=True):
        return sh([str(self.helper), command], cwd=d, env=env, check=check)

    def manifests(self, d):
        return [x for x in yaml.safe_load_all((d / "output/delivery/kubernetes.yaml").read_text()) if x]

    def test_standalone_migration_job_examples(self):
        for component in COMPONENTS:
            d = self.render(component)
            for name in ("helm-migrate-job.yaml", "argocd-migrate-job.yaml"):
                with self.subTest(component=component, name=name):
                    job = yaml.safe_load((d / "deploy" / name).read_text())
                    pod = job["spec"]["template"]["spec"]
                    container = pod["containers"][0]
                    self.assertIs(container["securityContext"]["readOnlyRootFilesystem"], True)
                    self.assertIn({"name": "tmp", "mountPath": "/tmp"}, container["volumeMounts"])
                    self.assertIn({"name": "tmp", "emptyDir": {}}, pod["volumes"])
                    self.assertEqual(job["metadata"]["name"], "order-migrate")

    def test_pipeline(self):
        for component in COMPONENTS:
            with self.subTest(component=component):
                d = self.render(component)
                main = yaml.safe_load((d / ".gitlab-ci.yml").read_text())
                delivery = yaml.safe_load((d / "deploy/gitlab-delivery.yml").read_text())
                self.assertEqual(main["include"], [{
                    "local": "/deploy/gitlab-delivery.yml",
                    "rules": [{"if": '$DELIVERY_ENABLED == "true"'}],
                }])
                self.assertEqual(main["stages"], delivery["stages"])
                for name in ("build", "test"):
                    self.assertEqual(main[name]["rules"][0], {
                        "if": '$DELIVERY_ENABLED == "true"', "when": "never"})

                def merged(name):
                    job = delivery[name]
                    parents = job.get("extends", [])
                    if isinstance(parents, str):
                        parents = [parents]
                    result = {}
                    for p in parents:
                        result.update(merged(p))
                    result.update(job)
                    return result

                names = [n for n in delivery if n.startswith("delivery-")]
                self.assertEqual(set(names), {
                    "delivery-generate", "delivery-build", "delivery-lint", "delivery-test",
                    "delivery-vuln", "delivery-image", "delivery-jobs", "delivery-deploy"})
                stages = delivery["stages"]
                for name in names:
                    job = merged(name)
                    self.assertIn(job["stage"], stages)
                    for need in job.get("needs", []):
                        dep = need if isinstance(need, str) else need["job"]
                        self.assertIn(dep, names)
                        self.assertLess(stages.index(merged(dep)["stage"]), stages.index(job["stage"]))
                    for script in job.get("before_script", []) + job.get("script", []):
                        sh(["sh", "-n"], input=script)

                text = lambda n: "\n".join(merged(n)["script"])
                self.assertIn("idl.lock", text("delivery-generate"))
                self.assertIn("make gen", text("delivery-generate"))
                self.assertIn("GOWORK=off go build", text("delivery-build"))
                self.assertIn("make lint", text("delivery-lint"))
                self.assertIn("TESTX_REQUIRE_MYSQL=1 GOWORK=off go test -race", text("delivery-test"))
                self.assertIn("govulncheck", text("delivery-vuln"))
                self.assertIn("--list-jobs", text("delivery-jobs"))
                self.assertIn("buildkit", merged("delivery-image")["image"]["name"])
                deploy = merged("delivery-deploy")
                self.assertTrue(all(r.get("when") in ("manual", "never") for r in deploy["rules"]))

                github = self.render(component, ci="github")
                self.assertFalse((github / "deploy/gitlab-delivery.yml").exists())

    def test_fetch_locked_contracts(self):
        d, env = self.setup_service()
        pipeline = yaml.safe_load((d / "deploy/gitlab-delivery.yml").read_text())
        script = pipeline["delivery-generate"]["script"][1]
        source = d / "source-idl"
        source.mkdir()
        sh(["git", "init", "-q", "-b", "test"], cwd=source)
        (source / "a.thrift").write_text("first")
        git = ["git", "-c", "user.name=test", "-c", "user.email=test@example.com"]
        sh(git + ["add", "."], cwd=source)
        sh(git + ["commit", "-qm", "first"], cwd=source)
        first = sh(["git", "rev-parse", "HEAD"], cwd=source).stdout.strip()
        (source / "a.thrift").write_text("second")
        sh(git + ["commit", "-qam", "second"], cwd=source)
        sh(["git", "config", "uploadpack.allowAnySHA1InWant", "true"], cwd=source)

        # Redirect the HTTPS URL to a local repository without changing the script.
        env.update(IDL_DIR=str(d / ".idl"), CI_SERVER_HOST="gitlab.example.com", IDL_PROJECT="shop/idl",
                   GIT_CONFIG_COUNT="1",
                   GIT_CONFIG_KEY_0="url." + source.as_uri() + ".insteadOf",
                   GIT_CONFIG_VALUE_0="https://gitlab.example.com/shop/idl.git")
        (d / "idl.lock").write_text(first + "\n")
        sh(["sh", "-c", script], cwd=d, env=env)
        self.assertEqual((d / ".idl/a.thrift").read_text(), "first")
        for bad in ("", "main", "--upload-pack=bad"):
            (d / "idl.lock").write_text(bad)
            self.assertNotEqual(sh(["sh", "-c", script], cwd=d, env=env, check=False).returncode, 0)
        (d / "idl.lock").unlink()
        self.assertNotEqual(sh(["sh", "-c", script], cwd=d, env=env, check=False).returncode, 0)

    def test_chart(self):
        for component in COMPONENTS:
            for mode in ("argocd", "helm"):
                with self.subTest(component=component, mode=mode):
                    d, env = self.setup_service(component)
                    env["DELIVERY_MODE"] = mode
                    (d / "migrations").mkdir()
                    (d / "migrations/000001_init.up.sql").write_text("SELECT 1;\n")
                    (d / "deploy/environments/prod.yaml").write_text(
                        "replicaCount: 3\n"
                        "migration:\n  secret: order-migrate\n"
                        "serviceIdentity:\n  enabled: true\n  audience: shop-rpc\n"
                        "ingress:\n  enabled: true\n  host: shop.example.com\n"
                        "networkPolicy:\n  enabled: true\n"
                        "podDisruptionBudget:\n  enabled: true\n")
                    self.helper_run(d, env, "prepare")
                    docs = self.manifests(d)
                    kinds = [x["kind"] for x in docs]
                    for kind in ("Deployment", "Service", "ServiceAccount", "Ingress",
                                 "NetworkPolicy", "PodDisruptionBudget"):
                        self.assertIn(kind, kinds)
                    jobs = {x["metadata"]["name"]: x for x in docs if x["kind"] == "Job"}
                    migration = jobs["order-migrate"]
                    verify = jobs["order-verify"]
                    self.assertEqual(migration["spec"]["template"]["spec"]["containers"][0]["args"],
                                     ["--migrate", "--migrate-dir=/app/migrations"])
                    self.assertEqual(verify["spec"]["template"]["spec"]["containers"][0]["args"], ["--verify"])
                    if mode == "argocd":
                        self.assertEqual(migration["metadata"]["annotations"]["argocd.argoproj.io/hook"], "PreSync")
                        self.assertEqual(verify["metadata"]["annotations"]["argocd.argoproj.io/hook"], "PostSync")
                        self.assertNotIn("helm.sh/hook", migration["metadata"]["annotations"])
                    else:
                        self.assertEqual(migration["metadata"]["annotations"]["helm.sh/hook"], "pre-install,pre-upgrade")
                        self.assertEqual(verify["metadata"]["annotations"]["helm.sh/hook"], "post-install,post-upgrade")
                        self.assertNotIn("argocd.argoproj.io/hook", verify["metadata"]["annotations"])

                    crons = [x for x in docs if x["kind"] == "CronJob"]
                    self.assertEqual([c["metadata"]["name"] for c in crons],
                                     ["order-permission-audit", "order-ledger-reconcile"])
                    self.assertEqual(crons[0]["spec"]["timeZone"], "Etc/UTC")
                    self.assertEqual(crons[0]["spec"]["concurrencyPolicy"], "Forbid")
                    self.assertEqual(
                        crons[1]["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["args"],
                        ["--job=ledger-reconcile"])
                    deployment = next(x for x in docs if x["kind"] == "Deployment")
                    self.assertEqual(deployment["spec"]["replicas"], 3)
                    for doc in docs:
                        if doc["kind"] in ("Deployment", "Job"):
                            pod = doc["spec"]["template"]["spec"]
                        elif doc["kind"] == "CronJob":
                            pod = doc["spec"]["jobTemplate"]["spec"]["template"]["spec"]
                        else:
                            continue
                        self.assertTrue(pod["securityContext"]["runAsNonRoot"])
                        self.assertEqual(pod["serviceAccountName"], "order")
                        self.assertTrue(pod["containers"][0]["image"].endswith("@sha256:" + "b" * 64))
                    secrets = migration["spec"]["template"]["spec"]["containers"][0]["envFrom"]
                    self.assertEqual(secrets, [
                        {"configMapRef": {"name": "order-env"}},
                        {"secretRef": {"name": "order-env"}},
                        {"secretRef": {"name": "order-migrate"}},
                    ])

    def test_chart_secrets_and_verification_host(self):
        for component in COMPONENTS:
            d = self.render(component)
            chart = d / "deploy/helm"
            for main, migration_secret, host in (
                ("order-env", "", ""),
                ("order-env", "order-migrate", "a.example.com"),
                ("", "order-migrate", "a.example.com:8443"),
                ("", "", ""),
            ):
                with self.subTest(component=component, main=main, migration=migration_secret, host=host):
                    overrides = d / "overrides.yaml"
                    values = {"secret": main, "migration": {"secret": migration_secret}}
                    if host:
                        values["verify"] = {"host": host}
                    overrides.write_text(yaml.safe_dump(values))
                    rendered = sh([
                        "helm", "template", "order", str(chart),
                        "-f", str(chart / "values.yaml"), "-f", str(overrides),
                        "--set", "image.repository=registry.example.com/shop/order",
                        "--set", "image.tag=test",
                    ]).stdout
                    docs = [x for x in yaml.safe_load_all(rendered) if x]
                    workloads = [x for x in docs if x["kind"] in ("Deployment", "Job")]
                    self.assertEqual(len(workloads), 3)
                    for doc in workloads:
                        container = doc["spec"]["template"]["spec"]["containers"][0]
                        expected = [{"configMapRef": {"name": "order-env"}}]
                        if main:
                            expected.append({"secretRef": {"name": main}})
                        if doc["metadata"]["name"] == "order-migrate" and migration_secret:
                            expected.append({"secretRef": {"name": migration_secret}})
                        self.assertEqual(container.get("envFrom") or [], expected)
                        env = {e["name"]: e.get("value") for e in container["env"]}
                        if component == "hertz-service":
                            port = yaml.safe_load((chart / "values.yaml").read_text())["service"]["port"]
                            self.assertEqual(env.get("VERIFY_BASE_URL"), f"http://order:{port}")
                            if host:
                                self.assertEqual(env.get("VERIFY_HOST"), host)
                            else:
                                self.assertNotIn("VERIFY_HOST", env)
                        else:
                            self.assertNotIn("VERIFY_BASE_URL", env)
                            self.assertNotIn("VERIFY_HOST", env)

    def test_defaults_and_invalid_jobs(self):
        d, env = self.setup_service(jobs=[])
        self.helper_run(d, env, "prepare")
        docs = self.manifests(d)
        self.assertFalse(any(x["kind"] == "CronJob" for x in docs))
        self.assertEqual([x["metadata"]["name"] for x in docs if x["kind"] == "Job"], ["order-verify"])
        self.assertEqual((d / "output/delivery/cronjobs.yaml").read_text(), "")

        env["DELIVERY_MIGRATE"] = "true"
        self.helper_run(d, env, "prepare")
        self.assertIn("order-migrate", [x["metadata"]["name"] for x in self.manifests(d)])

        long_service = "s" * 53
        d2, env2 = self.setup_service(service=long_service)
        self.helper_run(d2, env2, "prepare")
        names = [x["metadata"]["name"] for x in self.manifests(d2) if x["kind"] == "CronJob"]
        self.assertEqual(len(set(names)), 2)
        self.assertTrue(all(len(n) <= 52 for n in names))

        for bad in (
            {},
            {"jobs": None},
            {"jobs": [{"name": "Bad Name", "schedule": "* * * * *", "timeout_seconds": 1}]},
            {"jobs": [{"name": "a", "schedule": "@daily", "timeout_seconds": 1}]},
            {"jobs": [{"name": "a", "schedule": "* * * * *", "timeout_seconds": 0}]},
            {"jobs": [{"name": "a", "schedule": "* * * * *", "timeout_seconds": 1}] * 2},
        ):
            (d / "output/delivery/jobs.json").write_text(json.dumps(bad))
            self.assertNotEqual(self.helper_run(d, env, "prepare", check=False).returncode, 0)

    def fake_bin(self, d, name, body):
        directory = d / "fake-bin"
        directory.mkdir(exist_ok=True)
        p = directory / name
        p.write_text("#!/usr/bin/env python3\n" + body)
        p.chmod(0o755)
        return str(directory)

    def test_build_and_direct_helm(self):
        d, env = self.setup_service()
        log = d / "calls.jsonl"
        body = r'''
import json, os, sys, base64
args = sys.argv[1:]
record = {"tool": os.path.basename(sys.argv[0]), "args": args}
if record["tool"] in ("buildctl-daemonless.sh", "buildctl"):
    cfg = json.load(open(os.path.join(os.environ["DOCKER_CONFIG"], "config.json")))
    record["auth"] = cfg["auths"]["registry.example.com"]["auth"]
    for i, a in enumerate(args):
        if a == "--secret":
            record["netrc"] = open(args[i+1].split("src=", 1)[1]).read()
        if a == "--metadata-file":
            json.dump({"containerimage.digest": "sha256:" + "c"*64}, open(args[i+1], "w"))
with open(os.environ["CALL_LOG"], "a") as f:
    f.write(json.dumps(record) + "\n")
'''
        self.fake_bin(d, "buildctl-daemonless.sh", body)
        bindir = self.fake_bin(d, "buildctl", body)
        env.update(PATH=bindir + os.pathsep + env["PATH"], CALL_LOG=str(log),
                   CI_REGISTRY="registry.example.com", CI_REGISTRY_IMAGE="registry.example.com/shop/order",
                   CI_REGISTRY_USER="gitlab-ci-token", CI_REGISTRY_PASSWORD="registry-secret",
                   CI_JOB_TOKEN="job-secret", CI_SERVER_HOST="gitlab.example.com",
                   GOPRIVATE="gitlab.example.com")
        r = self.helper_run(d, env, "build")
        call = json.loads(log.read_text().splitlines()[0])
        self.assertIn("build-arg:BINARY_FROM=build", call["args"])
        self.assertTrue(any(a.startswith("type=image,") and a.endswith(",push=true") for a in call["args"]))
        self.assertEqual(base64.b64decode(call["auth"]).decode(), "gitlab-ci-token:registry-secret")
        self.assertIn("job-secret", call["netrc"])
        self.assertNotIn("registry-secret", r.stdout + r.stderr)
        self.assertEqual(json.loads((d / "output/delivery/image.json").read_text())["digest"], "sha256:" + "c" * 64)

        env["BUILDKIT_HOST"] = "tcp://buildkit:1234"
        self.helper_run(d, env, "build")
        call = json.loads(log.read_text().splitlines()[-1])
        self.assertEqual(call["tool"], "buildctl")
        self.assertEqual(call["args"][:2], ["--addr", "tcp://buildkit:1234"])

        env["DELIVERY_MODE"] = "helm"
        self.helper_run(d, env, "prepare")
        self.fake_bin(d, "helm", body)
        self.assertNotEqual(self.helper_run(d, env, "deploy", check=False).returncode, 0)
        env["KUBECONFIG"] = str(d / "kubeconfig")
        self.helper_run(d, env, "deploy")
        call = json.loads(log.read_text().splitlines()[-1])
        self.assertEqual(call["tool"], "helm")
        self.assertEqual(call["args"][:3], ["upgrade", "--install", "order"])
        self.assertIn("--wait", call["args"])
        self.assertIn("order-prod", call["args"])

        env["CI_PIPELINE_ID"] = "13"
        self.assertNotEqual(self.helper_run(d, env, "deploy", check=False).returncode, 0)

    def test_argocd(self):
        d, env = self.setup_service()
        self.helper_run(d, env, "prepare")

        remote = d / "remote.git"
        seed = d / "seed"
        sh(["git", "init", "-q", "--bare", "-b", "deployments", str(remote)])
        sh(["git", "init", "-q", "-b", "deployments", str(seed)])
        (seed / "README").write_text("deployments\n")
        git = ["git", "-c", "user.name=test", "-c", "user.email=test@example.com"]
        sh(git + ["add", "."], cwd=seed)
        sh(git + ["commit", "-qm", "initial"], cwd=seed)
        sh(["git", "push", "-q", str(remote), "deployments"], cwd=seed)

        repo_url = "https://gitlab.example.com/shop/deployments.git"
        state = {"phase": "Succeeded", "syncs": [], "path": "order/prod", "operation": None}

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self):
                app = {
                    "spec": {
                        "source": {
                            "repoURL": repo_url, "targetRevision": "deployments", "path": state["path"],
                            "helm": {"valueFiles": ["values.yaml", "values-environment.yaml", "values-release.yaml"]},
                        },
                        "destination": {"namespace": "order-prod"},
                    },
                    "status": {},
                }
                op = state["operation"]
                if op:
                    app["status"] = {
                        "operationState": op,
                        "sync": {"status": "Synced", "revision": op["syncResult"]["revision"]},
                        "health": {"status": "Healthy"},
                    }
                b = json.dumps(app).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def authorized(self):
                if self.headers.get("Authorization") != "Bearer argo-secret":
                    self.send_error(401)
                    return False
                return True

            def do_GET(self):
                if self.authorized():
                    self.reply()

            def do_POST(self):
                if not self.authorized():
                    return
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                state["syncs"].append(body)
                state["operation"] = {
                    "phase": state["phase"],
                    "message": "verification failed" if state["phase"] == "Failed" else "",
                    "startedAt": str(len(state["syncs"])),
                    "operation": {"sync": {"revision": body["revision"]}, "info": body.get("info", [])},
                    "syncResult": {"revision": body["revision"]},
                }
                self.reply()

        cert = d / "cert.pem"
        key = d / "key.pem"
        sh(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key),
            "-out", str(cert), "-days", "1", "-subj", "/CN=localhost",
            "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1"])
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        env.update(
            DELIVERY_GITOPS_REPO=repo_url,
            DELIVERY_GITOPS_BRANCH="deployments",
            DELIVERY_GITOPS_TOKEN="git-secret",
            ARGOCD_SERVER=f"https://localhost:{server.server_port}",
            ARGOCD_AUTH_TOKEN="argo-secret",
            ARGOCD_CA_FILE=str(cert),
            DELIVERY_POLL_INTERVAL="10ms",
            DELIVERY_TIMEOUT="5s",
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="url." + remote.as_uri() + ".insteadOf",
            GIT_CONFIG_VALUE_0=repo_url,
        )
        self.helper_run(d, env, "deploy")
        revision = sh(["git", "--git-dir", str(remote), "rev-parse", "deployments"]).stdout.strip()
        self.assertEqual(state["syncs"][-1]["revision"], revision)
        self.assertTrue(state["syncs"][-1]["prune"])
        files = sh(["git", "--git-dir", str(remote), "ls-tree", "-r", "--name-only", "deployments"]).stdout.splitlines()
        self.assertIn("order/prod/templates/cronjobs.yaml", files)
        self.assertIn("order/prod/values-release.yaml", files)
        self.assertIn("README", files)

        # Retrying the same release does not create another commit.
        self.helper_run(d, env, "deploy")
        self.assertEqual(sh(["git", "--git-dir", str(remote), "rev-parse", "deployments"]).stdout.strip(), revision)

        state["phase"] = "Failed"
        r = self.helper_run(d, env, "deploy", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("verification failed", r.stderr)

        state["phase"] = "Succeeded"
        state["path"] = "another/prod"
        count = len(state["syncs"])
        r = self.helper_run(d, env, "deploy", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(len(state["syncs"]), count)
        state["path"] = "order/prod"

        # An older pipeline cannot overwrite a newer deployment.
        env["CI_PIPELINE_ID"] = "20"
        self.helper_run(d, env, "prepare")
        self.helper_run(d, env, "deploy")
        env["CI_PIPELINE_ID"] = "12"
        self.helper_run(d, env, "prepare")
        r = self.helper_run(d, env, "deploy", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("older than deployed pipeline", r.stderr)

        env["DELIVERY_GITOPS_PATH"] = "../outside"
        r = self.helper_run(d, env, "deploy", check=False)
        self.assertNotEqual(r.returncode, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
