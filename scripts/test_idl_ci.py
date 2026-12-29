#!/usr/bin/env python3
"""Runs the IDL compatibility pipelines of both templates against local Git repositories."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import textwrap

ROOT = Path(__file__).resolve().parent.parent
COMPONENTS = ("kitex-service", "hertz-service")
ZERO = "0" * 40


def extract(path, provider):
    text = path.read_text()
    marker = "    - |\n" if provider == "gitlab" else "        run: |\n"
    start = text.rindex(marker) + len(marker)
    end = text.rindex("{{- end}}")
    return textwrap.dedent(text[start:end])


def main():
    count = 0
    with tempfile.TemporaryDirectory(prefix="idl-ci-test-") as tmp:
        tmp = Path(tmp)
        home = tmp / "home"
        home.mkdir()
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        log = tmp / "lint.log"
        fake_go = bin_dir / "go"
        fake_go.write_text('#!/bin/sh\nprintf "%s\\n" "$@" >> "$TEST_LINT_LOG"\n')
        fake_go.chmod(0o755)
        env = {
            "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
            "HOME": str(home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
            "TEST_LINT_LOG": str(log),
            "DEVKIT_VERSION": "v0.41.0",
        }

        def git(cwd, *args):
            r = subprocess.run(["git", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
                               cwd=cwd, env=env, text=True, capture_output=True)
            if r.returncode:
                raise RuntimeError(f"git {args}: {r.stdout}\n{r.stderr}")
            return r.stdout.strip()

        source = tmp / "source"
        source.mkdir()
        git(source, "init", "-q", "-b", "main")
        git(source, "commit", "-q", "--allow-empty", "-m", "root")
        root = git(source, "rev-parse", "HEAD")

        root_clone = tmp / "root"
        git(tmp, "clone", "-q", source.as_uri(), str(root_clone))

        git(source, "checkout", "-q", "-b", "feature/change")
        git(source, "commit", "-q", "--allow-empty", "-m", "feature\n\nparent is only text here")
        feature = git(source, "rev-parse", "HEAD")
        git(source, "checkout", "-q", "main")
        git(source, "commit", "-q", "--allow-empty", "-m", "main")
        main_commit = git(source, "rev-parse", "HEAD")

        work = tmp / "work"
        git(tmp, "clone", "-q", "--single-branch", "-b", "main", source.as_uri(), str(work))
        git(work, "fetch", "-q", "origin", "feature/change")

        shallow = tmp / "shallow"
        git(tmp, "clone", "-q", "--depth", "1", "--single-branch", "-b", "main", source.as_uri(), str(shallow))

        for component in COMPONENTS:
            for provider, relative in (
                ("gitlab", ".gitlab-ci.yml.tmpl"),
                ("github", ".github/workflows/idl-compat.yml.tmpl"),
            ):
                script = extract(ROOT / "components" / component / "idl-ci" / relative, provider)

                def check(name, variables, expected=None, cwd=work, fail=False):
                    nonlocal count
                    if log.exists():
                        log.unlink()
                    r = subprocess.run(["sh", "-c", script], cwd=cwd, env={**env, **variables},
                                       text=True, capture_output=True)
                    label = f"{component}/{provider}: {name}"
                    args = log.read_text().splitlines() if log.exists() else []
                    if fail:
                        assert r.returncode != 0, f"{label}: expected failure\n{r.stdout}\n{r.stderr}"
                        assert not args, f"{label}: lint ran unexpectedly: {args}"
                    elif expected is None:
                        assert r.returncode == 0, f"{label}: {r.stdout}\n{r.stderr}"
                        assert not args, f"{label}: expected initial skip: {args}"
                        assert "Initial push" in r.stdout, label
                    else:
                        assert r.returncode == 0, f"{label}: {r.stdout}\n{r.stderr}"
                        assert args[-2:] == ["--idl-base", expected], f"{label}: {args}, expected {expected}"
                    count += 1

                def push(before, source_name="push"):
                    if provider == "gitlab":
                        v = {"CI_PIPELINE_SOURCE": source_name, "CI_COMMIT_BRANCH": "main",
                             "CI_DEFAULT_BRANCH": "main"}
                        if before is not None:
                            v["CI_COMMIT_BEFORE_SHA"] = before
                        return v
                    v = {"EVENT": "push" if source_name == "push" else source_name,
                         "DEFAULT_BRANCH": "main"}
                    if before is not None:
                        v["BEFORE"] = before
                    return v

                check("initial root push", push(ZERO), cwd=root_clone)
                check("root commit without baseline metadata", push(None), cwd=root_clone, fail=True)
                check("manual pipeline on root", push(ZERO, "web"), cwd=root_clone, fail=True)
                check("normal push", push(root), expected=root)
                check("new branch or missing previous commit", push(ZERO), expected=root)
                check("manual pipeline", push(ZERO, "web"), expected=root)
                check("scheduled pipeline", push(None, "schedule"), expected=root)
                check("unavailable previous commit", push("1" * 40), fail=True)
                check("shallow manual pipeline", push(ZERO, "web"), expected=root, cwd=shallow)

                if provider == "gitlab":
                    # Remove remote-tracking refs to model a checkout that did not fetch them.
                    for ref in git(work, "for-each-ref", "--format=%(refname)", "refs/remotes/origin").splitlines():
                        if ref != "refs/remotes/origin/HEAD":
                            git(work, "update-ref", "-d", ref)
                    git(work, "checkout", "-q", "--detach", feature)
                    branch = {"CI_PIPELINE_SOURCE": "push", "CI_COMMIT_BRANCH": "feature/change",
                              "CI_DEFAULT_BRANCH": "main", "CI_COMMIT_BEFORE_SHA": ZERO}
                    check("feature branch fetches default branch", branch, expected=root)
                    mr = {"CI_PIPELINE_SOURCE": "merge_request_event",
                          "CI_MERGE_REQUEST_TARGET_BRANCH_NAME": "main", "CI_DEFAULT_BRANCH": "main"}
                    check("merge request fetches target", mr, expected=root)
                    check("merge request uses supplied base",
                          {**mr, "CI_MERGE_REQUEST_DIFF_BASE_SHA": root}, expected=root)
                    check("merge request falls back when supplied base is unavailable",
                          {**mr, "CI_MERGE_REQUEST_DIFF_BASE_SHA": "2" * 40}, expected=root)
                    check("missing target branch",
                          {**mr, "CI_MERGE_REQUEST_TARGET_BRANCH_NAME": "missing"}, fail=True)
                    check("unspecified target branch",
                          {**mr, "CI_MERGE_REQUEST_TARGET_BRANCH_NAME": ""}, fail=True)
                    git(work, "checkout", "-q", "--detach", root)
                    check("root commit on a feature branch still needs comparison", branch, expected=root)
                    git(work, "checkout", "-q", "--detach", main_commit)
                else:
                    git(work, "checkout", "-q", "--detach", feature)
                    pr = {"EVENT": "pull_request", "PR_BASE": main_commit, "PR_TARGET": "main",
                          "DEFAULT_BRANCH": "main"}
                    check("pull request", pr, expected=root)
                    check("pull request fetches missing base", {**pr, "PR_BASE": ""}, expected=root)
                    check("pull request fetches unavailable base", {**pr, "PR_BASE": "2" * 40}, expected=root)
                    check("missing pull request target",
                          {**pr, "PR_BASE": "", "PR_TARGET": "missing"}, fail=True)
                    git(work, "checkout", "-q", "--detach", main_commit)

                # Reset the shallow clone so the other template also tests unshallowing.
                shutil.rmtree(shallow)
                git(tmp, "clone", "-q", "--depth", "1", "--single-branch", "-b", "main",
                    source.as_uri(), str(shallow))

    print(f"idl-ci tests passed ({count} cases)")


if __name__ == "__main__":
    main()
