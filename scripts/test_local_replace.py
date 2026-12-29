#!/usr/bin/env python3
"""Tests for the service templates' CI check of committed local replace directives."""
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent.parent
COMPONENTS = ("kitex-service", "hertz-service")


def run(args, cwd, env=None, check=True):
    r = subprocess.run(args, cwd=cwd, env=env, text=True, capture_output=True)
    if check and r.returncode:
        raise RuntimeError(f"{args} failed:\n{r.stdout}\n{r.stderr}")
    return r


def main():
    scripts = [(ROOT / "components" / c / "files/scripts/check-local-replace.go") for c in COMPONENTS]
    if scripts[0].read_bytes() != scripts[1].read_bytes():
        raise SystemExit("the two templates' check-local-replace.go files differ")

    base = "module example.com/service\n\ngo 1.22\n\n"
    cases = [
        ("no replacements", base, {}, False),
        ("versioned replacement", base + "replace github.com/apache/thrift => github.com/apache/thrift v0.13.0\n", {}, False),
        ("fork replacement", base + "replace example.com/a v1.0.0 => example.com/b v1.1.0\n", {}, False),
        ("comment", base + "// replace example.com/a => ../lib\n", {}, False),
        ("relative", base + "replace example.com/a => ../lib\n", {}, True),
        ("same directory", base + "replace example.com/a => ./lib\n", {}, True),
        ("absolute", base + "replace example.com/a => /opt/lib\n", {}, True),
        ("block and quoted spaces", base + 'replace (\n example.com/a v1.0.0 => "../my lib"\n)\n', {}, True),
        ("nested module", base, {"nested module/go.mod": base + "replace example.com/a => ../lib\n"}, True),
        ("invalid module", "this is not a go.mod\n", {}, True),
    ]

    with tempfile.TemporaryDirectory(prefix="local-replace-") as tmp:
        tmp = Path(tmp)
        binary = tmp / "check"
        env = dict(os.environ, GOWORK="off", GOFLAGS="")
        run(["go", "build", "-o", str(binary), str(scripts[0])], ROOT, env)

        for name, content, extra, rejected in cases:
            repo = Path(tempfile.mkdtemp(dir=tmp))
            run(["git", "init", "-q", "-b", "test"], repo)
            (repo / "go.mod").write_text(content)
            for path, data in extra.items():
                p = repo / path
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(data)
            # A local workspace is allowed and is not part of the check.
            (repo / "go.work").write_text("go 1.22\n\nuse .\n")
            run(["git", "add", "."], repo)
            # Create the commit without relying on the developer's git hooks.
            tree = run(["git", "write-tree"], repo).stdout.strip()
            commit = run(["git", "-c", "user.name=test", "-c", "user.email=test@example.com",
                          "commit-tree", tree, "-m", "test"], repo).stdout.strip()
            run(["git", "update-ref", "HEAD", commit], repo)

            # The committed content decides, even if the working tree differs.
            if rejected and name == "relative":
                (repo / "go.mod").write_text(base)
            r = run([str(binary)], repo, env, check=False)
            if (r.returncode != 0) != rejected:
                raise SystemExit(f"{name}: exit {r.returncode}, expected rejected={rejected}\n{r.stdout}{r.stderr}")
            print(f"ok - {name}")


if __name__ == "__main__":
    main()
